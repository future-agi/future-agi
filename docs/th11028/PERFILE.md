# TH-11028 per-file accounts pytest, abe4cfdc vs tip

Counts are total/passed/failed (errors included)/skipped. Each file ran in its own process with a 600 s cap. "NOT RUN" means the time limit was reached first, and ABSENT means the file does not exist on that arm.

| file                                                                               | abe4cfdc (total/passed/failed/skipped) | tip             | NEW failures at tip |
| ---------------------------------------------------------------------------------- | -------------------------------------- | --------------- | ------------------- |
| `accounts/tests/test_2fa_enforcement.py`                                           | 11/11/0/0                              | 11/11/0/0       |                     |
| `accounts/tests/test_2fa_login_flow.py`                                            | 10/10/0/0                              | 10/10/0/0       |                     |
| `accounts/tests/test_account_recovery_commands.py`                                 | 19/19/0/0                              | 19/19/0/0       |                     |
| `accounts/tests/test_activation_link_refusal.py`                                   | 13/13/0/0                              | 13/13/0/0       |                     |
| `accounts/tests/test_admin_invited_by.py`                                          | 1/1/0/0                                | 1/1/0/0         |                     |
| `accounts/tests/test_annotation_notifications.py`                                  | 7/7/0/0                                | 7/7/0/0         |                     |
| `accounts/tests/test_api_key_expiry_boundaries.py`                                 | 36/36/0/0                              | 36/36/0/0       |                     |
| `accounts/tests/test_api_key_expiry_invalidation.py`                               | 33/33/0/0                              | 33/33/0/0       |                     |
| `accounts/tests/test_api_key_read_scope.py`                                        | 50/50/0/0                              | 50/50/0/0       |                     |
| `accounts/tests/test_api_key_revocation.py`                                        | 7/7/0/0                                | 7/7/0/0         |                     |
| `accounts/tests/test_api_secret_explicit_env.py`                                   | ABSENT                                 | 24/24/0/0       |                     |
| `accounts/tests/test_api_secret_hashing.py`                                        | 18/18/0/0                              | 18/18/0/0       |                     |
| `accounts/tests/test_api_secret_migration.py`                                      | 2/2/0/0                                | 2/2/0/0         |                     |
| `accounts/tests/test_api_secret_migration_locks.py`                                | TIMEOUT (600 s)                        | TIMEOUT (600 s) |                     |
| `accounts/tests/test_api_secret_retired_pepper.py`                                 | 2/2/0/0                                | 2/2/0/0         |                     |
| `accounts/tests/test_api_secret_rollout.py`                                        | 4/4/0/0                                | 4/4/0/0         |                     |
| `accounts/tests/test_api_secret_seal_failures.py`                                  | 2/2/0/0                                | 2/2/0/0         |                     |
| `accounts/tests/test_api_secret_system_keys.py`                                    | 4/3/1/0                                | 4/3/1/0         |                     |
| `accounts/tests/test_api_secret_timing.py`                                         | 8/8/0/0                                | 8/8/0/0         |                     |
| `accounts/tests/test_api_secrets_command.py`                                       | 15/15/0/0                              | 15/15/0/0       |                     |
| `accounts/tests/test_appsmith_user_create_membership.py`                           | NOT RUN                                | 1/1/0/0         |                     |
| `accounts/tests/test_auth_cache_boundary_r3.py`                                    | 18/18/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_auth_cache_no_raw_bearer.py`                                  | 7/7/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_auth_cache_no_raw_bearer_r2.py`                               | 22/22/0/0                              | 22/22/0/0       |                     |
| `accounts/tests/test_authentication.py`                                            | 19/19/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_aws_marketplace_launch_identity.py`                           | 7/7/0/0                                | 7/7/0/0         |                     |
| `accounts/tests/test_aws_marketplace_signup_recovery.py`                           | 10/10/0/0                              | 10/10/0/0       |                     |
| `accounts/tests/test_aws_onboarding_attempt.py`                                    | 5/5/0/0                                | 5/5/0/0         |                     |
| `accounts/tests/test_base_data_paths_offline.py`                                   | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_cached_bearer_authority.py`                                   | 30/30/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_coding_agent_key_admission.py`                                | 63/63/0/0                              | 63/63/0/0       |                     |
| `accounts/tests/test_comprehensive_login_rbac_e2e.py`                              | 44/44/0/0                              | 44/44/0/0       |                     |
| `accounts/tests/test_config_endpoint.py`                                           | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_contract_serializers.py`                                      | 7/7/0/0                                | 7/7/0/0         |                     |
| `accounts/tests/test_create_organization.py`                                       | 14/14/0/0                              | 14/14/0/0       |                     |
| `accounts/tests/test_create_user.py`                                               | 5/5/0/0                                | 5/5/0/0         |                     |
| `accounts/tests/test_cross_org_isolation.py`                                       | NOT RUN                                | 4/4/0/0         |                     |
| `accounts/tests/test_data_isolation_e2e.py`                                        | 33/33/0/0                              | 33/33/0/0       |                     |
| `accounts/tests/test_demo_dataset_content.py`                                      | 9/9/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_demo_seed_default_workspace.py`                               | 9/7/0/0                                | 9/7/0/0         |                     |
| `accounts/tests/test_demo_seed_new_signup.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_demo_seed_recovery.py`                                        | TIMEOUT (600 s)                        | TIMEOUT (600 s) |                     |
| `accounts/tests/test_demo_trace_clickhouse.py`                                     | 4/4/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_demotion_cap_stale_seat.py`                                   | 2/2/0/0                                | 2/2/0/0         |                     |
| `accounts/tests/test_demotion_caps_workspace_levels.py`                            | NOT RUN                                | 8/8/0/0         |                     |
| `accounts/tests/test_e2e_invite_permissions.py`                                    | 36/36/0/0                              | 36/36/0/0       |                     |
| `accounts/tests/test_e2e_member_table_workspace.py`                                | 50/50/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_e2e_multi_org_lifecycle.py`                                   | 40/39/1/0                              | 40/39/1/0       |                     |
| `accounts/tests/test_e2e_resend_reactivate.py`                                     | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_e2e_role_and_removal.py`                                      | 73/73/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_empty_request_contracts.py`                                   | 3/3/0/0                                | 3/3/0/0         |                     |
| `accounts/tests/test_envelope_admin_token_policy.py`                               | 41/41/0/0                              | 41/41/0/0       |                     |
| `accounts/tests/test_envelope_admission.py`                                        | 11/11/0/0                              | 11/11/0/0       |                     |
| `accounts/tests/test_erased_account_profile.py`                                    | NOT RUN                                | 1/1/0/0         |                     |
| `accounts/tests/test_eval_workspace_readonly.py`                                   | 4/4/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_exception_handler.py`                                         | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_first_checks_observe.py`                                      | 5/5/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_first_checks_quick_tests.py`                                  | NOT RUN                                | 2/2/0/0         |                     |
| `accounts/tests/test_gateway_content_bridge.py`                                    | 18/18/0/0                              | 18/18/0/0       |                     |
| `accounts/tests/test_gcp_marketplace_cancel_and_wire_types.py`                     | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_generate_disposable_domains.py`                               | 20/20/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_grant_redaction.py`                                           | NOT RUN                                | 2/2/0/0         |                     |
| `accounts/tests/test_handoff_browser_binding.py`                                   | 61/61/0/0                              | 61/61/0/0       |                     |
| `accounts/tests/test_handoff_exchange_cr07_r1.py`                                  | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_backfill_boundary_flow.py`                         | 13/13/0/0                              | 13/13/0/0       |                     |
| `accounts/tests/test_hard_erase_callgraph_flow.py`                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_census_flow.py`                                    | 6/6/0/0                                | 6/6/0/0         |                     |
| `accounts/tests/test_hard_erase_contract.py`                                       | 8/8/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_credential_registry_flow.py`                       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_cursor_flow.py`                                    | 2/2/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_cut_health_flow.py`                                | NOT RUN                                | 7/7/0/0         |                     |
| `accounts/tests/test_hard_erase_db.py`                                             | 15/15/0/0                              | 15/15/0/0       |                     |
| `accounts/tests/test_hard_erase_effects_db.py`                                     | 4/4/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_entry_db.py`                                       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_entry_flow.py`                                     | 5/0/5/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_exceptions_flow.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_fixture_flow.py`                                   | 1/1/0/0                                | 1/1/0/0         |                     |
| `accounts/tests/test_hard_erase_flow.py`                                           | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_historical_db.py`                                  | NOT RUN                                | 3/3/0/0         |                     |
| `accounts/tests/test_hard_erase_historical_flow.py`                                | 7/7/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_instant_eval_db.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_issuance_flow.py`                                  | 7/7/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_keys_flow.py`                                      | NOT RUN                                | 1/1/0/0         |                     |
| `accounts/tests/test_hard_erase_lifecycle_flow.py`                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_migration_boundary_connections.py`                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_migrations_flow.py`                                | 10/10/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_pin_text.py`                                       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_r2_db.py`                                          | 11/11/0/0                              | 11/11/0/0       |                     |
| `accounts/tests/test_hard_erase_r2_flow.py`                                        | NOT RUN                                | 6/6/0/0         |                     |
| `accounts/tests/test_hard_erase_r2d_db.py`                                         | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_r2d_flow.py`                                       | 5/5/0/0                                | 5/5/0/0         |                     |
| `accounts/tests/test_hard_erase_r2f5_flow.py`                                      | 8/8/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_r2f6_flow.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_r2f7_flow.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_r2f8_flow.py`                                      | NOT RUN                                | 7/7/0/0         |                     |
| `accounts/tests/test_hard_erase_r2f_db.py`                                         | 3/3/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_r2f_flow.py`                                       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_races.py`                                          | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_sql_flow.py`                                       | 5/5/0/0                                | 5/5/0/0         |                     |
| `accounts/tests/test_hard_erase_sql_source.py`                                     | NOT RUN                                | 7/6/1/0         |                     |
| `accounts/tests/test_hard_erase_unconstrained_db.py`                               | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_hard_erase_unconstrained_flow.py`                             | 23/23/0/0                              | 23/23/0/0       |                     |
| `accounts/tests/test_hard_erase_venue_flow.py`                                     | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_host_events_ca_trust.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_host_events_capture.py`                                       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_host_events_contract.py`                                      | 28/28/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_host_events_interop.py`                                       | NOT RUN                                | 2/0/0/2         |                     |
| `accounts/tests/test_host_events_relay.py`                                         | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_host_events_secret_volume.py`                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_host_events_url_parity.py`                                    | 2/2/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_ingest_key_refused.py`                                        | 5/5/0/0                                | 5/5/0/0         |                     |
| `accounts/tests/test_invitation_acceptance_contract.py`                            | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_invitation_bearer.py`                                         | NOT RUN                                | 75/75/0/0       |                     |
| `accounts/tests/test_invitation_boundary_contract.py`                              | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_invitation_expiry.py`                                         | 19/19/0/0                              | 19/19/0/0       |                     |
| `accounts/tests/test_invitation_key_auth.py`                                       | 15/10/5/0                              | 15/10/5/0       |                     |
| `accounts/tests/test_invitation_legacy_link.py`                                    | 30/30/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_invitation_monitoring.py`                                     | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_invitation_refusal_sentence.py`                               | NOT RUN                                | 21/21/0/0       |                     |
| `accounts/tests/test_invite_email_failure.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_invite_login_workspace_e2e.py`                                | NOT RUN                                | 30/30/0/0       |                     |
| `accounts/tests/test_key_cache_publish_timeout.py`                                 | 3/3/0/0                                | 3/3/0/0         |                     |
| `accounts/tests/test_key_retirement_migration.py`                                  | 3/3/0/0                                | 3/3/0/0         |                     |
| `accounts/tests/test_key_without_members.py`                                       | 1/1/0/0                                | 1/1/0/0         |                     |
| `accounts/tests/test_keyless_provisioning.py`                                      | NOT RUN                                | 6/6/0/0         |                     |
| `accounts/tests/test_keys.py`                                                      | 71/71/0/0                              | 71/71/0/0       |                     |
| `accounts/tests/test_lifecycle_capture.py`                                         | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_lifecycle_contract.py`                                        | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_lifecycle_interop.py`                                         | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_login_deactivated.py`                                         | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_login_error_codes.py`                                         | NOT RUN                                | 56/56/0/0       |                     |
| `accounts/tests/test_marketplace_signup_default_workspace.py`                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_member_removal.py`                                            | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_member_removal_marker.py`                                     | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_member_removal_workspaces.py`                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_migration_graph.py`                                           | 2/2/0/0                                | 2/2/0/0         |                     |
| `accounts/tests/test_multi_org.py`                                                 | NOT RUN                                | 53/53/0/0       |                     |
| `accounts/tests/test_multi_org_auth.py`                                            | 44/44/0/0                              | 44/44/0/0       |                     |
| `accounts/tests/test_multi_org_endpoints.py`                                       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_offboard_actor_rank.py`                                       | NOT RUN                                | 19/19/0/0       |                     |
| `accounts/tests/test_offboarding_concurrency.py`                                   | 16/16/0/0                              | 16/16/0/0       |                     |
| `accounts/tests/test_offboarding_cross_org.py`                                     | 23/20/3/0                              | 23/20/3/0       |                     |
| `accounts/tests/test_offboarding_no_global_delete.py`                              | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_offboarding_sibling_routes.py`                                | 27/25/2/0                              | 27/25/2/0       |                     |
| `accounts/tests/test_omega_auth_time.py`                                           | NOT RUN                                | 20/20/0/0       |                     |
| `accounts/tests/test_omega_gateway_bridge.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_omega_observe_target.py`                                      | 10/10/0/0                              | 10/10/0/0       |                     |
| `accounts/tests/test_omega_rate_window.py`                                         | 10/10/0/0                              | 10/10/0/0       |                     |
| `accounts/tests/test_omega_session_api_key.py`                                     | 12/12/0/0                              | 12/12/0/0       |                     |
| `accounts/tests/test_omega_session_exchange.py`                                    | NOT RUN                                | 33/32/1/0       |                     |
| `accounts/tests/test_omega_session_key_limits.py`                                  | 5/5/0/0                                | 5/5/0/0         |                     |
| `accounts/tests/test_omega_session_secret_volume.py`                               | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_omega_session_signing.py`                                     | 18/18/0/0                              | 18/18/0/0       |                     |
| `accounts/tests/test_omega_trigger_admission.py`                                   | NOT RUN                                | 4/4/0/0         |                     |
| `accounts/tests/test_openapi_input_defaults.py`                                    | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_org_e2e.py`                                                   | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_org_member_remove_authz.py`                                   | 4/4/0/0                                | 4/4/0/0         |                     |
| `accounts/tests/test_organization.py`                                              | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_organization_delete_commit.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_organization_selector_failclosed.py`                          | NOT RUN                                | 36/36/0/0       |                     |
| `accounts/tests/test_passkey_public_address.py`                                    | NOT RUN                                | 22/22/0/0       |                     |
| `accounts/tests/test_passkeys.py`                                                  | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_password_reset_token_purpose.py`                              | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_password_reset_unavailable_copy.py`                           | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_personal_key_architecture.py`                                 | 3/3/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_personal_key_contracts.py`                                    | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_personal_key_guidance.py`                                     | 1/1/0/0                                | 1/1/0/0         |                     |
| `accounts/tests/test_personal_keys.py`                                             | 18/17/1/0                              | 18/17/1/0       |                     |
| `accounts/tests/test_platform_grants.py`                                           | NOT RUN                                | 2/2/0/0         |                     |
| `accounts/tests/test_post_registration.py`                                         | 15/15/0/0                              | 15/15/0/0       |                     |
| `accounts/tests/test_rbac_comprehensive.py`                                        | NOT RUN                                | 24/24/0/0       |                     |
| `accounts/tests/test_rbac_contracts.py`                                            | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_rbac_permission_primitives.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_rbac_regressions.py`                                          | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_reactivate_grantable_seats.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_reconnect_supersession.py`                                    | 6/6/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_recovery_codes.py`                                            | NOT RUN                                | 11/11/0/0       |                     |
| `accounts/tests/test_replace_unedited_demo_rows.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_replace_unedited_demo_rows_command.py`                        | 21/21/0/0                              | 21/21/0/0       |                     |
| `accounts/tests/test_replace_unedited_demo_rows_docs.py`                           | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_resend_invite_containment.py`                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_restart_demo_seeding_command.py`                              | NOT RUN                                | 14/14/0/0       |                     |
| `accounts/tests/test_retirement_cutover.py`                                        | 21/21/0/0                              | 21/21/0/0       |                     |
| `accounts/tests/test_retirement_manifest.py`                                       | 4/4/0/0                                | 4/4/0/0         |                     |
| `accounts/tests/test_retirement_reconnect_interface.py`                            | 3/3/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_retirement_repush_refusal.py`                                 | NOT RUN                                | 8/8/0/0         |                     |
| `accounts/tests/test_retirement_review_fixes.py`                                   | 29/29/0/0                              | 29/29/0/0       |                     |
| `accounts/tests/test_retirement_upgrade.py`                                        | TIMEOUT (600 s)                        | NOT RUN         |                     |
| `accounts/tests/test_role_change_actor_rank.py`                                    | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_seat_admission_text.py`                                       | NOT RUN                                | 12/12/0/0       |                     |
| `accounts/tests/test_seat_level_clamp.py`                                          | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_service_grant_console_run.py`                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_service_grant_run_authorization.py`                           | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_session_security.py`                                          | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_sign_in_cache_outage_database_checks.py`                      | NOT RUN                                | 9/9/0/0         |                     |
| `accounts/tests/test_signup.py`                                                    | 143/141/2/0                            | 143/141/2/0     |                     |
| `accounts/tests/test_signup_default_workspace.py`                                  | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_socket_ticket_error_report.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_socket_ticket_session.py`                                     | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_sos_login_admin.py`                                           | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_sso_step_up.py`                                               | 36/36/0/0                              | 36/36/0/0       |                     |
| `accounts/tests/test_sso_step_up_nonce_db.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_sso_step_up_session_bind.py`                                  | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_switch_preferences.py`                                        | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_tenant_lifecycle_class.py`                                    | 12/11/1/0                              | 12/11/1/0       |                     |
| `accounts/tests/test_tenant_lifecycle_guard.py`                                    | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_third_party_gating.py`                                        | 47/47/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_token_cache_fallback.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_totp.py`                                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_transactional_flush_under_hard_erase_guard.py`                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_upgrade_gives_an_organization_its_default_workspace.py`       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_upgrade_gives_signed_in_people_an_organization_membership.py` | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_user.py`                                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_user_info_organization.py`                                    | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_user_onboard.py`                                              | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace.py`                                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_account_operations.py`                              | 4/4/0/0                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_contract_serializers.py`                            | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_guard_round3.py`                                    | 23/23/0/0                              | 23/23/0/0       |                     |
| `accounts/tests/test_workspace_landing.py`                                         | 62/62/0/0                              | 62/62/0/0       |                     |
| `accounts/tests/test_workspace_landing_boundary.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_landing_contexts.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_landing_prebuilt.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_landing_resolver.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_landing_unscoped.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_management.py`                                      | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_member_fk.py`                                       | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_org_access_enforcement.py`                          | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_recovery_markers.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_selector_oracle.py`                                 | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_session_recovery.py`                                | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_workspace_unavailable.py`                                     | 54/54/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_workspace_unavailable_recovery.py`                            | 19/19/0/0                              | NOT RUN         |                     |
| `accounts/tests/test_workspace_write_recovery.py`                                  | NOT RUN                                | NOT RUN         |                     |
| `accounts/tests/test_wsl_merge_auth.py`                                            | 31/31/0/0                              | 31/31/0/0       |                     |
