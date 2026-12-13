package guardrails

import (
	"context"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// metadataCaptureGuardrail waits until released, then reports the metadata
// and caller metadata keys its input carried at that moment.
type metadataCaptureGuardrail struct {
	name       string
	release    chan struct{}
	seen       chan map[string]string
	seenCaller chan []string
}

func (g *metadataCaptureGuardrail) Name() string { return g.name }
func (g *metadataCaptureGuardrail) Stage() Stage { return StagePre }
func (g *metadataCaptureGuardrail) Check(ctx context.Context, input *CheckInput) *CheckResult {
	select {
	case <-g.release:
	case <-ctx.Done():
		return nil
	}
	seen := make(map[string]string, len(input.Metadata))
	for k, v := range input.Metadata {
		seen[k] = v
	}
	g.seen <- seen
	g.seenCaller <- slices.Clone(input.CallerMetadataKeys)
	return &CheckResult{Pass: true}
}

// An async check runs after the request has ended. It sees the request's own
// metadata and caller metadata keys as they were when the check was started,
// without the caller's gateway key, however the request's map and key list
// are reused afterwards.
func TestEngine_AsyncCheckGetsOwnMetadataWithoutCredentials(t *testing.T) {
	const gatewayKey = "sk-agentcc-async-test-0000000000"
	g := &metadataCaptureGuardrail{
		name:       "async-meta",
		release:    make(chan struct{}),
		seen:       make(chan map[string]string, 1),
		seenCaller: make(chan []string, 1),
	}
	engine := NewEngine(config.GuardrailsConfig{
		Enabled:        true,
		DefaultTimeout: 5 * time.Second,
		Rules: []config.GuardrailRuleConfig{
			{Name: "async-meta", Stage: "pre", Mode: "async", Action: "log"},
		},
	}, map[string]Guardrail{"async-meta": g})

	metadata := map[string]string{
		"authorization": "Bearer " + gatewayKey,
		"org_id":        "org-1",
		"custom_tag":    "prod",
	}
	callerKeys := []string{"custom_tag"}
	result := engine.RunPre(context.Background(), &CheckInput{
		Request:            &models.ChatCompletionRequest{Model: "gpt-4o"},
		Metadata:           metadata,
		CallerMetadataKeys: callerKeys,
	}, nil, policy.RequestPolicyNone)
	if result.Blocked {
		t.Fatal("an async check must not block")
	}

	// The request ends and its pooled map and key list are reused before the
	// check reads them.
	metadata["org_id"] = "org-2"
	callerKeys[0] = "other_tag"
	close(g.release)

	select {
	case seen := <-g.seen:
		if _, ok := seen["authorization"]; ok {
			t.Error("the async check received the caller's gateway key")
		}
		if seen["org_id"] != "org-1" {
			t.Errorf("org_id = %q, want the request's own org-1", seen["org_id"])
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the async check did not run")
	}
	if got := <-g.seenCaller; !slices.Equal(got, []string{"custom_tag"}) {
		t.Errorf("caller metadata keys = %v, want the request's own [custom_tag]", got)
	}
	if metadata["authorization"] == "" {
		t.Error("the request's own metadata was changed")
	}
}
