import { http, HttpResponse } from "msw";

export const LIVE_VIEW_IDS = Object.freeze({
  testExecutionId: "11111111-1111-4111-8111-111111111111",
  runTestId: "22222222-2222-4222-8222-222222222222",
  environmentId: "33333333-3333-4333-8333-333333333333",
  secondEnvironmentId: "88888888-8888-4888-8888-888888888888",
  callExecutionPassedId: "44444444-4444-4444-8444-444444444441",
  callExecutionFailedId: "44444444-4444-4444-8444-444444444442",
  callExecutionRunningId: "44444444-4444-4444-8444-444444444443",
  callExecutionQueuedId: "44444444-4444-4444-8444-444444444444",
  groupId: "66666666-6666-4666-8666-666666666666",
  fixRunId: "77777777-7777-4777-8777-777777777777",
  shareToken: "shr_liveview_01JEXAMPLETOKEN",
  idempotencyKey: "idem-run-20261204-001",
});

export const LIVE_VIEW_FIXTURES = {
  alkV14Events: {
    heartbeat: {
      active: ["cancel-subscription__t1"],
      queued: 1,
    },
    scenario_turn: {
      scenario_key: "cancel-subscription__t1",
      turn: 1,
      role: "agent",
      participant: "Support Agent",
      start_ms: 4200,
      end_ms: 8900,
      text: "I can look up your annual subscription and check refund eligibility now.",
      truncated: false,
      interrupted: false,
      tool_calls: [
        {
          id: "tc_01",
          name: "lookup_subscription",
          status: "ok",
          latency_ms: 185,
          args_preview: '{"account_id":"acct_102"}',
          result_preview: '{"plan":"annual","eligible":true}',
        },
      ],
      handoff: null,
    },
    scenario_turn_handoff: {
      scenario_key: "billing-escalation__t1",
      turn: 2,
      role: "worker",
      participant: "Billing Specialist",
      start_ms: 9100,
      end_ms: 13400,
      text: "Taking over to issue the prorated credit.",
      truncated: false,
      interrupted: true,
      tool_calls: [],
      handoff: {
        from: "Support Coordinator",
        to: "Billing Specialist",
      },
    },
    scenario_grading: {
      scenario_key: "cancel-subscription__t1",
    },
    provider_paused: {
      provider: "vapi",
      status_code: 429,
      retry_after_s: 30,
      queued: 14,
    },
    provider_resumed: {
      provider: "vapi",
    },
    call_monitor: {
      scenario_key: "cancel-subscription__t1",
      provider: "vapi",
      listen_url:
        "wss://monitor.vapi.example/calls/call_991/listen?sig=exampletoken",
      expires_at: "2026-12-04T10:45:00.000Z",
    },
    call_monitor_redacted: {
      scenario_key: "cancel-subscription__t1",
      provider: "vapi",
      expires_at: "2026-12-04T10:45:00.000Z",
      redacted: true,
    },
    call_connected: {
      scenario_key: "cancel-subscription__t1",
      provider_call_id: "vapi_call_01JEXAMPLE",
    },
  },
  snapshotRunning: {
    cursor: "18",
    server_now: "2026-12-04T10:15:30.000Z",
    run: {
      test_execution_id: LIVE_VIEW_IDS.testExecutionId,
      run_test_id: LIVE_VIEW_IDS.runTestId,
      environment_id: LIVE_VIEW_IDS.environmentId,
      ordinal: 3,
      status: "running",
      started_at: "2026-12-04T10:12:00.000Z",
      ended_at: null,
      last_event_at: "2026-12-04T10:15:27.000Z",
      agent: {
        type_stage: "call",
        connector: "vapi",
        provider: "vapi",
        multi_agent: false,
      },
      versions: {
        agent_label: "v4",
        environment_label: "v2",
        suite_label: "v7",
      },
      counts: {
        total: 4,
        queued: 1,
        running: 1,
        grading: 0,
        done: 2,
        passed: 1,
        failed: 1,
        not_scored: 0,
        interrupted: 0,
        not_started: 0,
      },
      critical: {
        total: 2,
        passed: 1,
        failed: 0,
      },
      pause: null,
      stop: null,
      stops: [],
      resume: {
        resumable: false,
        finished: null,
        unfinished: null,
        history: [],
      },
      epoch: null,
      group: null,
      listen_live: {
        available: true,
        reason: null,
      },
    },
    trials: [
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionPassedId,
        scenario_id: "55555555-5555-4555-8555-555555555551",
        scenario_key: "billing-refund-eligible__t1",
        scenario_name: "Eligible refund request",
        persona_label: "Calm returning customer",
        trial_index: 1,
        critical: true,
        state: "done",
        verdict: "passed",
        ended_reason: null,
        started_at: "2026-12-04T10:12:04.000Z",
        ended_at: "2026-12-04T10:13:10.000Z",
        turn_count: 6,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionFailedId,
        scenario_id: "55555555-5555-4555-8555-555555555552",
        scenario_key: "expired-promo-code__t1",
        scenario_name: "Expired promo code refusal",
        persona_label: "Impatient buyer",
        trial_index: 1,
        critical: false,
        state: "done",
        verdict: "failed",
        ended_reason: null,
        started_at: "2026-12-04T10:13:12.000Z",
        ended_at: "2026-12-04T10:14:20.000Z",
        turn_count: 8,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionRunningId,
        scenario_id: "55555555-5555-4555-8555-555555555553",
        scenario_key: "cancel-subscription__t1",
        scenario_name: "Cancel annual subscription",
        persona_label: "Detail-oriented subscriber",
        trial_index: 1,
        critical: true,
        state: "running",
        verdict: null,
        ended_reason: null,
        started_at: "2026-12-04T10:14:25.000Z",
        ended_at: null,
        turn_count: 2,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionQueuedId,
        scenario_id: "55555555-5555-4555-8555-555555555554",
        scenario_key: "address-change__t1",
        scenario_name: "Update shipping address",
        persona_label: "First-time caller",
        trial_index: 1,
        critical: false,
        state: "queued",
        verdict: null,
        ended_reason: null,
        started_at: null,
        ended_at: null,
        turn_count: 0,
      },
    ],
  },
  snapshotPaused: {
    cursor: "22",
    server_now: "2026-12-04T10:16:00.000Z",
    run: {
      test_execution_id: LIVE_VIEW_IDS.testExecutionId,
      run_test_id: LIVE_VIEW_IDS.runTestId,
      environment_id: LIVE_VIEW_IDS.environmentId,
      ordinal: 3,
      status: "running",
      started_at: "2026-12-04T10:12:00.000Z",
      ended_at: null,
      last_event_at: "2026-12-04T10:15:55.000Z",
      agent: {
        type_stage: "call",
        connector: "vapi",
        provider: "vapi",
        multi_agent: false,
      },
      versions: {
        agent_label: "v4",
        environment_label: "v2",
        suite_label: "v7",
      },
      counts: {
        total: 4,
        queued: 2,
        running: 0,
        grading: 0,
        done: 2,
        passed: 1,
        failed: 1,
        not_scored: 0,
        interrupted: 0,
        not_started: 0,
      },
      critical: {
        total: 2,
        passed: 1,
        failed: 0,
      },
      pause: {
        provider: "vapi",
        status_code: 429,
        retry_after_s: 30,
        since: "2026-12-04T10:15:50.000Z",
      },
      stop: null,
      stops: [],
      resume: {
        resumable: false,
        finished: null,
        unfinished: null,
        history: [],
      },
      epoch: null,
      group: {
        id: LIVE_VIEW_IDS.groupId,
        member_count: 2,
        position: 1,
      },
      listen_live: {
        available: false,
        reason: "not_connected",
      },
    },
    trials: [
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionPassedId,
        scenario_id: "55555555-5555-4555-8555-555555555551",
        scenario_key: "billing-refund-eligible__t1",
        scenario_name: "Eligible refund request",
        persona_label: "Calm returning customer",
        trial_index: 1,
        critical: true,
        state: "done",
        verdict: "passed",
        ended_reason: null,
        started_at: "2026-12-04T10:12:04.000Z",
        ended_at: "2026-12-04T10:13:10.000Z",
        turn_count: 6,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionFailedId,
        scenario_id: "55555555-5555-4555-8555-555555555552",
        scenario_key: "expired-promo-code__t1",
        scenario_name: "Expired promo code refusal",
        persona_label: "Impatient buyer",
        trial_index: 1,
        critical: false,
        state: "done",
        verdict: "failed",
        ended_reason: null,
        started_at: "2026-12-04T10:13:12.000Z",
        ended_at: "2026-12-04T10:14:20.000Z",
        turn_count: 8,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionRunningId,
        scenario_id: "55555555-5555-4555-8555-555555555553",
        scenario_key: "cancel-subscription__t1",
        scenario_name: "Cancel annual subscription",
        persona_label: "Detail-oriented subscriber",
        trial_index: 1,
        critical: true,
        state: "queued",
        verdict: null,
        ended_reason: null,
        started_at: null,
        ended_at: null,
        turn_count: 0,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionQueuedId,
        scenario_id: "55555555-5555-4555-8555-555555555554",
        scenario_key: "address-change__t1",
        scenario_name: "Update shipping address",
        persona_label: "First-time caller",
        trial_index: 1,
        critical: false,
        state: "queued",
        verdict: null,
        ended_reason: null,
        started_at: null,
        ended_at: null,
        turn_count: 0,
      },
    ],
  },
  snapshotStopped: {
    cursor: "31",
    server_now: "2026-12-04T10:18:00.000Z",
    run: {
      test_execution_id: LIVE_VIEW_IDS.testExecutionId,
      run_test_id: LIVE_VIEW_IDS.runTestId,
      environment_id: LIVE_VIEW_IDS.environmentId,
      ordinal: 3,
      status: "stopped",
      started_at: "2026-12-04T10:12:00.000Z",
      ended_at: "2026-12-04T10:17:15.000Z",
      last_event_at: "2026-12-04T10:17:10.000Z",
      agent: {
        type_stage: "call",
        connector: "vapi",
        provider: "vapi",
        multi_agent: false,
      },
      versions: {
        agent_label: "v4",
        environment_label: "v2",
        suite_label: "v7",
      },
      counts: {
        total: 4,
        queued: 0,
        running: 0,
        grading: 0,
        done: 2,
        passed: 1,
        failed: 1,
        not_scored: 0,
        interrupted: 1,
        not_started: 1,
      },
      critical: {
        total: 2,
        passed: 1,
        failed: 0,
      },
      pause: null,
      stop: {
        status: "confirmed",
        kind: "provider",
        provider: "Vapi",
        requested_at: "2026-12-04T10:16:40.000Z",
        confirmed_at: "2026-12-04T10:17:15.000Z",
        confirmed_by: "provider_call_ended",
        reason: null,
        check_window_minutes: 5,
        cleanup_grace_minutes: 10,
      },
      stops: [
        {
          status: "confirmed",
          kind: "provider",
          provider: "Vapi",
          requested_at: "2026-12-04T10:16:40.000Z",
          confirmed_at: "2026-12-04T10:17:15.000Z",
          confirmed_by: "provider_call_ended",
          reason: null,
          check_window_minutes: 5,
          cleanup_grace_minutes: 10,
        },
      ],
      resume: {
        resumable: true,
        finished: 2,
        unfinished: 2,
        history: [],
      },
      epoch: {
        fix_run_id: LIVE_VIEW_IDS.fixRunId,
        issue_id: "ISS-402",
        step: "reproduce",
        url: `/dashboard/simulate/environments/${LIVE_VIEW_IDS.environmentId}/improvements/${LIVE_VIEW_IDS.fixRunId}`,
      },
      group: null,
      listen_live: {
        available: false,
        reason: "call_ended",
      },
    },
    trials: [
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionPassedId,
        scenario_id: "55555555-5555-4555-8555-555555555551",
        scenario_key: "billing-refund-eligible__t1",
        scenario_name: "Eligible refund request",
        persona_label: "Calm returning customer",
        trial_index: 1,
        critical: true,
        state: "done",
        verdict: "passed",
        ended_reason: null,
        started_at: "2026-12-04T10:12:04.000Z",
        ended_at: "2026-12-04T10:13:10.000Z",
        turn_count: 6,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionFailedId,
        scenario_id: "55555555-5555-4555-8555-555555555552",
        scenario_key: "expired-promo-code__t1",
        scenario_name: "Expired promo code refusal",
        persona_label: "Impatient buyer",
        trial_index: 1,
        critical: false,
        state: "done",
        verdict: "failed",
        ended_reason: null,
        started_at: "2026-12-04T10:13:12.000Z",
        ended_at: "2026-12-04T10:14:20.000Z",
        turn_count: 8,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionRunningId,
        scenario_id: "55555555-5555-4555-8555-555555555553",
        scenario_key: "cancel-subscription__t1",
        scenario_name: "Cancel annual subscription",
        persona_label: "Detail-oriented subscriber",
        trial_index: 1,
        critical: true,
        state: "interrupted",
        verdict: null,
        ended_reason: {
          code: "user_canceled",
          domain: "infrastructure",
          text: "Stopped before the trial finished.",
        },
        started_at: "2026-12-04T10:14:25.000Z",
        ended_at: "2026-12-04T10:16:45.000Z",
        turn_count: 2,
      },
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionQueuedId,
        scenario_id: "55555555-5555-4555-8555-555555555554",
        scenario_key: "address-change__t1",
        scenario_name: "Update shipping address",
        persona_label: "First-time caller",
        trial_index: 1,
        critical: false,
        state: "not_started",
        verdict: null,
        ended_reason: {
          code: "user_canceled",
          domain: "infrastructure",
          text: "Didn't start — the run was stopped.",
        },
        started_at: null,
        ended_at: null,
        turn_count: 0,
      },
    ],
  },
  eventsPage: {
    events: [
      {
        seq: 19,
        type: "scenario_turn",
        at: "2026-12-04T10:15:31.200Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          scenario_key: "cancel-subscription__t1",
          turn: 1,
          role: "agent",
          participant: "Support Agent",
          start_ms: 4200,
          end_ms: 8900,
          text: "I can look up your annual subscription and check refund eligibility now.",
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: "tc_01",
              name: "lookup_subscription",
              status: "ok",
              latency_ms: 185,
              args_preview: '{"account_id":"acct_102"}',
              result_preview: '{"plan":"annual","eligible":true}',
            },
          ],
          handoff: null,
        },
      },
      {
        seq: 20,
        type: "call_monitor",
        at: "2026-12-04T10:15:32.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          scenario_key: "cancel-subscription__t1",
          provider: "vapi",
          expires_at: "2026-12-04T10:45:00.000Z",
          redacted: true,
        },
      },
    ],
    cursor: "20",
    has_more: false,
  },
  trialEvidenceLive: {
    turns: [
      {
        scenario_key: "cancel-subscription__t1",
        turn: 0,
        role: "caller",
        participant: "Detail-oriented subscriber",
        start_ms: 0,
        end_ms: 3800,
        text: "Hi, I would like to cancel my annual plan and ask about a refund.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "cancel-subscription__t1",
        turn: 1,
        role: "agent",
        participant: "Support Agent",
        start_ms: 4200,
        end_ms: 8900,
        text: "I can look up your annual subscription and check refund eligibility now.",
        truncated: false,
        interrupted: false,
        tool_calls: [
          {
            id: "tc_01",
            name: "lookup_subscription",
            status: "ok",
            latency_ms: 185,
            args_preview: '{"account_id":"acct_102"}',
            result_preview: '{"plan":"annual","eligible":true}',
          },
        ],
        handoff: null,
      },
    ],
    subgoals: [],
    evals: [],
    recording: null,
    listen: {
      available: true,
      url: "wss://monitor.vapi.example/calls/call_991/listen?sig=exampletoken",
      reason: null,
    },
    final: false,
  },
  trialEvidenceFinal: {
    turns: [
      {
        scenario_key: "billing-refund-eligible__t1",
        turn: 0,
        role: "caller",
        participant: "Calm returning customer",
        start_ms: 0,
        end_ms: 3100,
        text: "Can I get a refund on my invoice from yesterday?",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
    ],
    subgoals: [
      {
        name: "Verify account ownership",
        passed: true,
        result: "passed",
        reason: null,
        judged: false,
      },
    ],
    evals: [
      {
        id: "eval-1",
        name: "Policy adherence",
        kind: "metric",
        score: 0.92,
        passed: true,
        reason: "Followed refund rules.",
        status: "succeeded",
        required: true,
      },
    ],
    recording: {
      combined_url:
        "https://storage.example/recordings/billing-refund-eligible.mp4",
      stereo_url: null,
      customer_url: null,
      assistant_url: null,
      duration_ms: 66000,
    },
    listen: {
      available: false,
      url: null,
      reason: "call_ended",
    },
    final: true,
  },
  wsEventFrame: {
    type: "event",
    seq: 19,
    event: {
      seq: 19,
      type: "scenario_turn",
      at: "2026-12-04T10:15:31.200Z",
      scenario_key: "cancel-subscription__t1",
      payload: {
        scenario_key: "cancel-subscription__t1",
        turn: 1,
        role: "agent",
        participant: "Support Agent",
        start_ms: 4200,
        end_ms: 8900,
        text: "I can look up your annual subscription and check refund eligibility now.",
        truncated: false,
        interrupted: false,
        tool_calls: [
          {
            id: "tc_01",
            name: "lookup_subscription",
            status: "ok",
            latency_ms: 185,
            args_preview: '{"account_id":"acct_102"}',
            result_preview: '{"plan":"annual","eligible":true}',
          },
        ],
        handoff: null,
      },
    },
  },
  wsResyncFrame: {
    type: "resync",
  },
  runNotCreated503: {
    code: "run_not_created",
    detail:
      "The scheduler was unavailable before your run started. Nothing was charged.",
  },
  runSubmitUnconfirmed202: {
    environment_id: LIVE_VIEW_IDS.environmentId,
    job_id: "99999999-9999-4999-8999-999999999999",
    run_id: "99999999-9999-4999-8999-999999999998",
    run_test_id: LIVE_VIEW_IDS.runTestId,
    test_execution_id: LIVE_VIEW_IDS.testExecutionId,
    scenario_count: 4,
    trials: 1,
    total_calls: 4,
    state: "queued",
    stage: "queued",
    max_credits: null,
    versions: {
      agent: { id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1", label: "v4" },
      environment: { id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2", label: "v2" },
      suite: { id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3", label: "v7" },
      split: null,
      locked_version: null,
    },
    warnings: [],
    selection: null,
    code: "run_submit_unconfirmed",
    idempotency_key: LIVE_VIEW_IDS.idempotencyKey,
  },
  byIdempotencyKey: {
    run_test_id: LIVE_VIEW_IDS.runTestId,
    test_execution_id: LIVE_VIEW_IDS.testExecutionId,
    status: "running",
  },
  resumePlan: {
    unfinished: [
      {
        scenario_key: "cancel-subscription__t1",
        scenario_name: "Cancel annual subscription",
        trial_index: 1,
      },
      {
        scenario_key: "address-change__t1",
        scenario_name: "Update shipping address",
        trial_index: 1,
      },
    ],
    finished_count: 2,
    external_action_tools: ["send_refund_email"],
  },
  costProvisional: {
    credits_total: 14.5,
    state: "provisional",
    final_reason: "Waiting for usage seal after sandbox cleanup.",
    by_action: [
      {
        action: "voice_call",
        quantity: 52.0,
        unit: "minutes",
        rate: 0.25,
        credits: 13.0,
        share: 0.8966,
      },
      {
        action: "grading",
        quantity: 52.0,
        unit: "trials",
        rate: 0.0288,
        credits: 1.5,
        share: 0.1034,
      },
    ],
    not_in_total: [
      {
        item: "Vapi call minutes (customer account)",
        status: "billed_by_provider",
        amount: 52.0,
        currency: "USD",
      },
    ],
    history: [
      {
        at: "2026-12-04T10:15:30.000Z",
        event: "52 trials metered",
        credits: 14.5,
      },
    ],
  },
  runGroupCreateRequest: {
    environment_ids: [
      LIVE_VIEW_IDS.environmentId,
      LIVE_VIEW_IDS.secondEnvironmentId,
    ],
    trials: 2,
  },
  runGroupCreateResponse: {
    group_id: LIVE_VIEW_IDS.groupId,
    runs: [
      {
        environment_id: LIVE_VIEW_IDS.environmentId,
        run_test_id: LIVE_VIEW_IDS.runTestId,
        test_execution_id: LIVE_VIEW_IDS.testExecutionId,
        status: "queued",
        error: null,
      },
      {
        environment_id: LIVE_VIEW_IDS.secondEnvironmentId,
        run_test_id: null,
        test_execution_id: null,
        status: "failed",
        error: {
          code: "environment_not_ready",
          message: "Environment build is not ready to run.",
        },
      },
    ],
  },
  runGroupDetail: {
    group_id: LIVE_VIEW_IDS.groupId,
    created_at: "2026-12-04T10:12:00.000Z",
    member_count: 2,
    members: [
      {
        environment_id: LIVE_VIEW_IDS.environmentId,
        environment_name: "Customer Support Line",
        position: 1,
        run_test_id: LIVE_VIEW_IDS.runTestId,
        test_execution_id: LIVE_VIEW_IDS.testExecutionId,
        status: "running",
        counts: {
          total: 4,
          queued: 1,
          running: 1,
          grading: 0,
          done: 2,
          passed: 1,
          failed: 1,
          not_scored: 0,
          interrupted: 0,
          not_started: 0,
        },
        error: null,
      },
      {
        environment_id: LIVE_VIEW_IDS.secondEnvironmentId,
        environment_name: "Billing Escalation Desk",
        position: 2,
        run_test_id: null,
        test_execution_id: null,
        status: "failed",
        counts: null,
        error: {
          code: "environment_not_ready",
          message: "Environment build is not ready to run.",
        },
      },
    ],
  },
  shareCreateRequest: {
    expires_in_days: 30,
  },
  shareResponse: {
    token: LIVE_VIEW_IDS.shareToken,
    url: `https://app.futureagi.com/shared/runs/${LIVE_VIEW_IDS.shareToken}`,
    expires_at: "2027-01-03T10:18:00.000Z",
    created_at: "2026-12-04T10:18:00.000Z",
  },
  sharedRunReport: {
    test_execution_id: LIVE_VIEW_IDS.testExecutionId,
    environment_name: "Customer Support Line",
    ordinal: 3,
    status: "stopped",
    started_at: "2026-12-04T10:12:00.000Z",
    ended_at: "2026-12-04T10:17:15.000Z",
    versions: {
      agent_label: "v4",
      environment_label: "v2",
      suite_label: "v7",
    },
    counts: {
      total: 4,
      queued: 0,
      running: 0,
      grading: 0,
      done: 2,
      passed: 1,
      failed: 1,
      not_scored: 0,
      interrupted: 1,
      not_started: 1,
    },
    critical: {
      total: 2,
      passed: 1,
      failed: 0,
    },
    stops: [
      {
        status: "confirmed",
        kind: "provider",
        provider: "Vapi",
        requested_at: "2026-12-04T10:16:40.000Z",
        confirmed_at: "2026-12-04T10:17:15.000Z",
        confirmed_by: "provider_call_ended",
        reason: null,
        check_window_minutes: 5,
        cleanup_grace_minutes: 10,
      },
    ],
    trials: [
      {
        call_execution_id: LIVE_VIEW_IDS.callExecutionPassedId,
        scenario_id: "55555555-5555-4555-8555-555555555551",
        scenario_key: "billing-refund-eligible__t1",
        scenario_name: "Eligible refund request",
        persona_label: "Calm returning customer",
        trial_index: 1,
        critical: true,
        state: "done",
        verdict: "passed",
        ended_reason: null,
        started_at: "2026-12-04T10:12:04.000Z",
        ended_at: "2026-12-04T10:13:10.000Z",
        turn_count: 6,
      },
    ],
    shared_at: "2026-12-04T10:18:00.000Z",
    expires_at: "2027-01-03T10:18:00.000Z",
  },
  runPlanExtended: {
    versions: {
      agent: { id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1", label: "v4" },
      environment: { id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2", label: "v2" },
      suite: { id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3", label: "v7" },
      split: null,
      locked_version: null,
    },
    warnings: [],
    bundle_cached: true,
    blocked_tools: [],
    runnable: true,
    blocked_code: null,
    held_back: 0,
    trials: 2,
    calls: 104,
    max_executions: 200,
    conversations: 104,
    readiness_lines: [
      {
        check: "start",
        status: "supported",
        detail: "Agent starts cleanly.",
      },
      {
        check: "cancel",
        status: "untested",
        detail: "Run can be stopped: untested.",
      },
    ],
    blockers: [
      {
        code: "runtime_native_command_missing",
        field: "start_command",
        message: "No start command configured for this agent.",
        fix: "Add the command that starts your agent server, then save and re-check.",
      },
    ],
    cost: {
      available: false,
      reason: "no_history",
      low: null,
      high: null,
      per_call_low: null,
      per_call_high: null,
      basis_runs: 0,
      assumptions: [],
      max_allowed: null,
    },
  },
};

export function createLiveViewHandlers(overrides = {}) {
  const {
    snapshot = LIVE_VIEW_FIXTURES.snapshotRunning,
    eventsPage = LIVE_VIEW_FIXTURES.eventsPage,
    trialEvidenceLive = LIVE_VIEW_FIXTURES.trialEvidenceLive,
    trialEvidenceFinal = LIVE_VIEW_FIXTURES.trialEvidenceFinal,
    resumePlan = LIVE_VIEW_FIXTURES.resumePlan,
    cost = LIVE_VIEW_FIXTURES.costProvisional,
    share = LIVE_VIEW_FIXTURES.shareResponse,
    sharedReport = LIVE_VIEW_FIXTURES.sharedRunReport,
    byIdempotencyKey = LIVE_VIEW_FIXTURES.byIdempotencyKey,
    runGroupCreateResponse = LIVE_VIEW_FIXTURES.runGroupCreateResponse,
    runGroupDetail = LIVE_VIEW_FIXTURES.runGroupDetail,
    runPlan = LIVE_VIEW_FIXTURES.runPlanExtended,
    submitOutcome = "confirmed",
  } = overrides;

  let activeShare = share;

  return [
    http.get("*/simulate/v3/test-executions/:testExecutionId/live/", () =>
      HttpResponse.json(snapshot),
    ),

    http.get(
      "*/simulate/v3/test-executions/:testExecutionId/live/events/",
      ({ request }) => {
        const searchParams = new URL(request.url).searchParams;
        const afterParam = searchParams.get("after");
        const afterSeq = afterParam ? Number.parseInt(afterParam, 10) : 0;
        const limitParam = searchParams.get("limit");
        const limit = limitParam ? Number.parseInt(limitParam, 10) : 200;
        const scenarioKey = searchParams.get("scenario_key");

        let filtered = eventsPage.events.filter(
          (item) => Number.isNaN(afterSeq) || item.seq > afterSeq,
        );
        if (scenarioKey) {
          filtered = filtered.filter(
            (item) => item.scenario_key === scenarioKey,
          );
        }
        const sliced = filtered.slice(0, Math.max(1, limit));
        const cursor =
          sliced.length > 0
            ? String(sliced[sliced.length - 1].seq)
            : afterParam || eventsPage.cursor;

        return HttpResponse.json({
          events: sliced,
          cursor,
          has_more: filtered.length > sliced.length,
        });
      },
    ),

    http.get(
      "*/simulate/v3/test-executions/:testExecutionId/live/trials/:callExecutionId/",
      ({ params }) => {
        const isFinalCall =
          params.callExecutionId === LIVE_VIEW_IDS.callExecutionPassedId ||
          params.callExecutionId === LIVE_VIEW_IDS.callExecutionFailedId;
        return HttpResponse.json(
          isFinalCall ? trialEvidenceFinal : trialEvidenceLive,
        );
      },
    ),

    http.get(
      "*/simulate/v3/test-executions/:testExecutionId/resume-plan/",
      () => HttpResponse.json(resumePlan),
    ),

    http.get("*/simulate/v3/test-executions/:testExecutionId/cost/", () =>
      HttpResponse.json(cost),
    ),

    http.get("*/simulate/v3/test-executions/:testExecutionId/share/", () => {
      if (!activeShare) {
        return HttpResponse.json(
          { status: false, code: "not_found", detail: "Share link not found." },
          { status: 404 },
        );
      }
      return HttpResponse.json(activeShare);
    }),

    http.post("*/simulate/v3/test-executions/:testExecutionId/share/", () => {
      activeShare = share;
      return HttpResponse.json(activeShare, { status: 201 });
    }),

    http.delete("*/simulate/v3/test-executions/:testExecutionId/share/", () => {
      activeShare = null;
      return new HttpResponse(null, { status: 204 });
    }),

    http.get("*/simulate/v3/shared-runs/:token/", ({ params }) => {
      if (!activeShare || params.token !== activeShare.token) {
        return HttpResponse.json(
          { status: false, code: "not_found", detail: "Shared run not found." },
          { status: 404 },
        );
      }
      return HttpResponse.json(sharedReport);
    }),

    http.get(
      "*/simulate/api/harness-environments/:id/runs/by-idempotency-key/",
      ({ request }) => {
        const key = new URL(request.url).searchParams.get("key");
        if (key !== LIVE_VIEW_IDS.idempotencyKey) {
          return HttpResponse.json(
            {
              status: false,
              code: "not_found",
              detail: "No run found for idempotency key.",
            },
            { status: 404 },
          );
        }
        return HttpResponse.json(byIdempotencyKey);
      },
    ),

    http.post(
      "*/simulate/api/harness-environments/:id/run/",
      async ({ request }) => {
        if (submitOutcome === "not_created") {
          return HttpResponse.json(LIVE_VIEW_FIXTURES.runNotCreated503, {
            status: 503,
          });
        }
        if (submitOutcome === "unconfirmed") {
          const idempotencyKey =
            request.headers.get("Idempotency-Key") ||
            LIVE_VIEW_IDS.idempotencyKey;
          return HttpResponse.json(
            {
              ...LIVE_VIEW_FIXTURES.runSubmitUnconfirmed202,
              versions: runPlan.versions,
              idempotency_key: idempotencyKey,
            },
            { status: 202 },
          );
        }
        return HttpResponse.json(
          {
            environment_id: LIVE_VIEW_IDS.environmentId,
            job_id: "99999999-9999-4999-8999-999999999999",
            run_id: "99999999-9999-4999-8999-999999999998",
            run_test_id: LIVE_VIEW_IDS.runTestId,
            test_execution_id: LIVE_VIEW_IDS.testExecutionId,
            scenario_count: 4,
            trials: 1,
            total_calls: 4,
            state: "queued",
            stage: "queued",
            versions: runPlan.versions,
            warnings: [],
            selection: null,
          },
          { status: 202 },
        );
      },
    ),

    http.get(
      "*/simulate/api/harness-environments/:id/run-plan/",
      ({ request }) => {
        const trialsParam = new URL(request.url).searchParams.get("trials");
        const trials = trialsParam ? Number.parseInt(trialsParam, 10) : 1;
        const runnableScenarios = Math.floor(runPlan.conversations / 2) || 52;
        return HttpResponse.json({
          ...runPlan,
          conversations:
            trialsParam && !Number.isNaN(trials)
              ? runnableScenarios * trials
              : runPlan.conversations,
        });
      },
    ),

    http.post("*/simulate/api/run-groups/", () =>
      HttpResponse.json(runGroupCreateResponse, { status: 202 }),
    ),

    http.get("*/simulate/api/run-groups/:groupId/", () =>
      HttpResponse.json(runGroupDetail),
    ),
  ];
}

export const liveViewHandlers = createLiveViewHandlers();
