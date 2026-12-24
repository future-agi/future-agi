package guardrails

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

type denyingPostPlugin struct{}

func (denyingPostPlugin) Name() string  { return "later-post-denier" }
func (denyingPostPlugin) Priority() int { return 900 }
func (denyingPostPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (denyingPostPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(models.ErrGuardrailBlocked("content_blocked", "later denial"))
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func capturePostDiagnosticsLogs(t *testing.T) *syncBuffer {
	t.Helper()
	var buf syncBuffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &buf
}

func TestPostDiagnosticsSuppressedOnStaticPostBlockAndFlushedOnAllow(t *testing.T) {
	t.Run("denied static post response discards buffered logs and uses fixed message", func(t *testing.T) {
		logs := capturePostDiagnosticsLogs(t)
		registry := map[string]Guardrail{
			"log-check": &mockGuardrail{
				name:   "log-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.8, Message: "detailed-log-quote"},
			},
			"block-check": &mockGuardrail{
				name:   "block-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.95, Message: "detailed-block-quote"},
			},
		}
		eng := NewEngine(config.GuardrailsConfig{
			Rules: []config.GuardrailRuleConfig{
				{Name: "log-check", Stage: "post", Mode: "sync", Action: "log", Threshold: 0.5},
				{Name: "block-check", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5},
			},
		}, registry)
		plugin := NewPlugin(eng, registry, nil, nil, nil)

		rc := orgPostContext()
		defer rc.Release()

		res := plugin.ProcessResponse(context.Background(), rc)
		if res.Error == nil {
			t.Fatal("expected post block error")
		}
		if !strings.Contains(res.Error.Message, postDenialMessage) || strings.Contains(res.Error.Message, "detailed-block-quote") {
			t.Fatalf("error message = %q, want sanitized %q without raw detail", res.Error.Message, postDenialMessage)
		}
		if res.FinalizeResponse == nil {
			t.Fatal("expected FinalizeResponse callback on ProcessResponse result")
		}
		res.FinalizeResponse(false)

		for i, gr := range rc.GuardrailResults {
			if gr.Message != postDenialMessage {
				t.Fatalf("GuardrailResults[%d].Message = %q, want %q", i, gr.Message, postDenialMessage)
			}
		}
		if got := rc.Metadata["guardrail_warnings"]; got != "" {
			t.Fatalf("guardrail_warnings = %q, want empty on denied response", got)
		}
		if strings.Contains(logs.String(), "detailed-log-quote") {
			t.Fatalf("expected deferred post log to be discarded on denial, got logs: %s", logs.String())
		}
	})

	t.Run("allowed static post response flushes deferred logs on finalize", func(t *testing.T) {
		logs := capturePostDiagnosticsLogs(t)
		registry := map[string]Guardrail{
			"log-check": &mockGuardrail{
				name:   "log-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.8, Message: "allowed-log-detail"},
			},
			"warn-check": &mockGuardrail{
				name:   "warn-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.7, Message: "allowed-warn-detail"},
			},
		}
		eng := NewEngine(config.GuardrailsConfig{
			Rules: []config.GuardrailRuleConfig{
				{Name: "log-check", Stage: "post", Mode: "sync", Action: "log", Threshold: 0.5},
				{Name: "warn-check", Stage: "post", Mode: "sync", Action: "warn", Threshold: 0.5},
			},
		}, registry)
		plugin := NewPlugin(eng, registry, nil, nil, nil)

		rc := orgPostContext()
		defer rc.Release()

		res := plugin.ProcessResponse(context.Background(), rc)
		if res.Error != nil {
			t.Fatalf("unexpected error: %v", res.Error)
		}
		if strings.Contains(logs.String(), "allowed-log-detail") {
			t.Fatalf("expected post log to be buffered before finalize, got logs: %s", logs.String())
		}
		if res.FinalizeResponse == nil {
			t.Fatal("expected FinalizeResponse callback")
		}
		res.FinalizeResponse(true)

		if !strings.Contains(logs.String(), "allowed-log-detail") {
			t.Fatalf("expected deferred post log to flush on accept, got logs: %s", logs.String())
		}
		if !strings.Contains(rc.Metadata["guardrail_warnings"], "allowed-warn-detail") {
			t.Fatalf("guardrail_warnings = %q, want warning preserved on accept", rc.Metadata["guardrail_warnings"])
		}
	})
}

func TestPostDiagnosticsUnwoundWhenLaterPostPluginDenies(t *testing.T) {
	logs := capturePostDiagnosticsLogs(t)
	registry := map[string]Guardrail{
		"log-check": &mockGuardrail{
			name:   "log-check",
			stage:  StagePost,
			result: &CheckResult{Pass: false, Score: 0.8, Message: "unwound-log-detail"},
		},
		"warn-check": &mockGuardrail{
			name:   "warn-check",
			stage:  StagePost,
			result: &CheckResult{Pass: false, Score: 0.7, Message: "unwound-warn-detail"},
		},
	}
	eng := NewEngine(config.GuardrailsConfig{
		Rules: []config.GuardrailRuleConfig{
			{Name: "log-check", Stage: "post", Mode: "sync", Action: "log", Threshold: 0.5},
			{Name: "warn-check", Stage: "post", Mode: "sync", Action: "warn", Threshold: 0.5},
		},
	}, registry)
	guardPlugin := NewPlugin(eng, registry, nil, nil, nil)
	pipe := pipeline.NewEngine(guardPlugin, denyingPostPlugin{})

	rc := orgPostContext()
	defer rc.Release()
	rc.Metadata["guardrail_warnings"] = "pre-stage-warning"

	blocked := pipe.RunPostPlugins(context.Background(), rc)
	if blocked == nil {
		t.Fatal("expected later post plugin denial")
	}
	if rc.Metadata["guardrail_warnings"] != "pre-stage-warning" {
		t.Fatalf("guardrail_warnings = %q, want pre-stage warning restored", rc.Metadata["guardrail_warnings"])
	}
	if len(rc.GuardrailResults) == 0 {
		t.Fatal("expected post GuardrailResults entries")
	}
	for i, gr := range rc.GuardrailResults {
		if gr.Message != postDenialMessage {
			t.Fatalf("GuardrailResults[%d].Message = %q, want %q", i, gr.Message, postDenialMessage)
		}
	}
	if strings.Contains(logs.String(), "unwound-log-detail") {
		t.Fatalf("expected deferred post log to be discarded when later plugin denies, got: %s", logs.String())
	}
}

func TestPostDiagnosticsBufferLifecycle(t *testing.T) {
	t.Run("denied discards pending and late records", func(t *testing.T) {
		d := &postDiagnostics{}
		count := 0
		d.record(func() { count++ })
		d.finalize(false)
		d.record(func() { count++ })
		if count != 0 {
			t.Fatalf("emitted count = %d, want 0", count)
		}
	})

	t.Run("accepted flushes pending and emits late records", func(t *testing.T) {
		d := &postDiagnostics{}
		count := 0
		d.record(func() { count++ })
		if count != 0 {
			t.Fatalf("emitted before finalize = %d, want 0", count)
		}
		d.finalize(true)
		if count != 1 {
			t.Fatalf("emitted after finalize = %d, want 1", count)
		}
		d.record(func() { count++ })
		if count != 2 {
			t.Fatalf("emitted after late record = %d, want 2", count)
		}
	})
}

func TestPostDenialMessageForExactClassificationOnly(t *testing.T) {
	const ruleName = "check"
	for _, preserved := range []string{
		`guardrail_unavailable: "check"`,
		`guardrail_misconfigured: "check"`,
		"guardrail_unavailable: could not snapshot guardrail input",
		`external guardrail "check": "judges" must be "says" or "shape"`,
		`futureagi guardrail "check": "judges" must be "says" or "shape"`,
		`webhook guardrail "check": "judges" must be "says" or "shape"`,
	} {
		if got := postDenialMessageFor(ruleName, preserved); got != preserved {
			t.Fatalf("postDenialMessageFor(%q, %q) = %q, want preserved", ruleName, preserved, got)
		}
	}
	for _, preserved := range []string{
		"Validation failed: matched deny pattern: (?i)forbidden-token",
		"Validation failed: message 0 exceeds max length (50 > 40); matched deny pattern: (?i)forbidden-token",
	} {
		if got := postDenialMessageFor("input-validation", preserved); got != preserved {
			t.Fatalf("postDenialMessageFor(input-validation, %q) = %q, want preserved", preserved, got)
		}
		if got := postDenialMessageFor(ruleName, preserved); got != postDenialMessage {
			t.Fatalf("postDenialMessageFor(%q, %q) = %q, want %q", ruleName, preserved, got, postDenialMessage)
		}
	}
	for _, replaced := range []string{
		"guardrail_unavailable: extra-checker-detail",
		"guardrail_misconfigured: extra-checker-detail",
		`guardrail_unavailable: "other"`,
		`webhook guardrail "other": "judges" must be "says" or "shape"`,
		`webhook guardrail "check": "judges" must be "says" or "shape" extra`,
		"Validation failed: arbitrary-detail",
		"detailed-block-quote",
	} {
		if got := postDenialMessageFor(ruleName, replaced); got != postDenialMessage {
			t.Fatalf("postDenialMessageFor(%q, %q) = %q, want %q", ruleName, replaced, got, postDenialMessage)
		}
	}
	if got := postDenialMessageFor("input-validation", "Validation failed: arbitrary-detail"); got != postDenialMessage {
		t.Fatalf("postDenialMessageFor(input-validation, arbitrary) = %q, want %q", got, postDenialMessage)
	}
}
