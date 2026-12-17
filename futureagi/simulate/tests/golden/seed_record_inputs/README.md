# Seed record inputs

These files hold the job documents the platform dispatches for a design reading
(`agent_reading_sandbox.reading_job_document`) and for the build that reading seeds
(`prepare_dispatch_payload` with `metadata.seeded_contract`), for one archive agent
and one LiveKit agent. Each document is cut to the fields agent-learning-kit's
`seed_contract.record_for` reads, with those its provider profile reads from the
agent's own config:

- `agent.mode`, `agent.connector`
- `agent.config.agent_name`, `agent.config.target_system_prompt`, `agent.config.phone_number`
- `source.kind`, `source.repository`, `source.commit_sha`, `source.archive_artifact_id`, `source.subfolder`
- `metadata.available_evals`, `metadata.generic_harness_v1`

A field the document does not carry is left out.

`simulate/tests/test_build_lifecycle_fixes.py` rebuilds the documents through the
platform's code and checks they equal these files. The agent-learning-kit repository
checks the same files with `record_for`: for each agent, the record made from
`*_reading.json` must equal the one made from `*_build.json`. The files hold only the
`record_for` inputs, not whole jobs: the agent-learning-kit check lays each one over a
fixed base job before `HarnessJob.model_validate` and `record_for`, and builds the
provider profile from the job's own agent config. A change to either
side's documents updates these files, and both checks run on them.
