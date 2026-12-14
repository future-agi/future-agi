package guardrails

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type alwaysTriggerReadOnlyCheck struct {
	name string
}

type nativeSnapshotObserver struct {
	alwaysTriggerReadOnlyCheck
	observe <-chan struct{}
	seen    chan string
}

func (g *nativeSnapshotObserver) Check(_ context.Context, input *CheckInput) *CheckResult {
	<-g.observe
	g.seen <- string(input.Request.Messages[0].Content)
	return &CheckResult{Pass: true}
}

func TestAsyncObserverOwnsItsInputBeforeNativeRewrite(t *testing.T) {
	observe := make(chan struct{})
	g := &nativeSnapshotObserver{observe: observe, seen: make(chan string, 1)}
	input := &CheckInput{Request: &models.ChatCompletionRequest{
		Messages: []models.Message{{Role: "user", Content: []byte(`"original"`)}},
	}}
	e := &Engine{asyncSem: make(chan struct{}, 1)}
	e.runAsync(context.Background(), resolvedRule{guardrail: g, timeout: time.Second}, input)
	input.Request.Messages[0].Content = []byte(`"replacement"`)
	close(observe)
	select {
	case got := <-g.seen:
		if got != `"original"` {
			t.Fatal("async observer shared the working request")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("observer did not report its snapshot")
	}
}

func (g *alwaysTriggerReadOnlyCheck) Name() string { return g.name }
func (g *alwaysTriggerReadOnlyCheck) Stage() Stage { return StagePre }
func (g *alwaysTriggerReadOnlyCheck) Check(_ context.Context, _ *CheckInput) *CheckResult {
	return &CheckResult{Score: 1, Message: "read-only match"}
}

func TestSettleNativeInputRewritePreservesReadOnlyAndKeyRows(t *testing.T) {
	newNativeContext := func(t *testing.T) *GuardrailPlugin {
		t.Helper()
		registry := map[string]Guardrail{
			"pii":       &keyTestCheck{name: "pii", mutate: true},
			"read-only": &alwaysTriggerReadOnlyCheck{name: "read-only"},
		}
		keyPol := keyTestPolicy("key-log", "enforce", "log", true)
		cfg := &tenant.GuardrailConfig{
			PipelineMode: "sequential",
			Checks: map[string]*tenant.GuardrailCheck{
				"pii":       {Enabled: true, Action: "log"},
				"read-only": {Enabled: true, Action: "log"},
			},
			KeyPolicies: []*tenant.KeyGuardrailPolicy{keyPol},
		}
		return keyTestPlugin(cfg, registry)
	}

	t.Run("committed_promotes_only_working_rewrite_rows", func(t *testing.T) {
		p := newNativeContext(t)
		rc := keyTestContext("key-a")
		defer rc.Release()
		rc.GuardrailRequest = rc.Request
		rc.Request = nil

		if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
			t.Fatalf("unexpected pre result: %+v", res)
		}
		// Before settlement, no row on a native route may already claim "redacted".
		for _, r := range rc.GuardrailResults {
			if r.Outcome == "redacted" {
				t.Fatalf("row marked redacted before wire scan/commit: %+v", r)
			}
		}

		SettleNativeInputRewrite(rc, true)

		var sawOrgPII, sawOrgReadOnly, sawKeyPII bool
		for _, r := range rc.GuardrailResults {
			switch {
			case r.PolicyScope == "org" && r.Name == "pii":
				sawOrgPII = true
				if r.Outcome != "redacted" || strings.Contains(r.Message, passThroughNote) {
					t.Fatalf("org remediator row outcome=%q want=redacted", r.Outcome)
				}
			case r.PolicyScope == "org" && r.Name == "read-only":
				sawOrgReadOnly = true
				if r.Outcome != "logged" {
					t.Fatalf("org read-only row outcome=%q want=logged", r.Outcome)
				}
			case r.PolicyScope == "key" && r.Name == "pii":
				sawKeyPII = true
				if r.Outcome != "logged" || !strings.Contains(r.Message, passThroughNote) {
					t.Fatalf("key inspection-only row outcome=%q want=logged", r.Outcome)
				}
			}
		}
		if !sawOrgPII || !sawOrgReadOnly || !sawKeyPII {
			t.Fatalf("missing expected rows: orgPII=%v orgReadOnly=%v keyPII=%v results=%+v",
				sawOrgPII, sawOrgReadOnly, sawKeyPII, rc.GuardrailResults)
		}
	})

	t.Run("rejected_never_marks_any_row_redacted", func(t *testing.T) {
		p := newNativeContext(t)
		rc := keyTestContext("key-a")
		defer rc.Release()
		rc.GuardrailRequest = rc.Request
		rc.Request = nil

		if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
			t.Fatalf("unexpected pre result: %+v", res)
		}
		if !rc.Flags.InputRemediationUnavailable {
			t.Fatal("selected inspection-only rewrite was not recorded")
		}

		SettleNativeInputRewrite(rc, false)

		for _, r := range rc.GuardrailResults {
			if r.Outcome == "redacted" {
				t.Fatalf("rejected commit marked row redacted: %+v", r)
			}
			if r.Name == "pii" && !strings.Contains(r.Message, passThroughNote) {
				t.Fatalf("uncommitted edit lost its pass-through notice: %+v", r)
			}
		}
	})
}
