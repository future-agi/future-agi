package otel

import (
	"context"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	otelpkg "github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

type frontierSpanCapture struct {
	spans []*otelpkg.Span
}

func (c *frontierSpanCapture) Export(spans []*otelpkg.Span) error {
	c.spans = append(c.spans, spans...)
	return nil
}
func (c *frontierSpanCapture) Shutdown() error { return nil }

func TestOTelPlugin_CachedReasoningTokensTraceparentAndSecretPIIRedaction(t *testing.T) {
	exp := &frontierSpanCapture{}
	p := NewWithExporter(exp, 1.0, true)
	p.tracePropagation = true
	p.SetRedactor(privacy.New(privacy.ModePatterns, []privacy.PatternConfig{
		{Name: "email", Pattern: `[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}`},
	}))

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = "req-otel-frontier-1"
	rc.EndpointType = "responses"
	rc.Model = "gpt-5"
	rc.Provider = "openai"
	rc.RequestHeaders = http.Header{"Traceparent": {"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}}

	p.ProcessRequest(context.Background(), rc)

	rc.Response = &models.ChatCompletionResponse{
		Model: "gpt-5",
		Usage: &models.Usage{
			PromptTokens:      1000,
			CompletionTokens:  400,
			TotalTokens:       1400,
			PromptDetails:     models.PromptTokensDetails{CachedTokens: 800},
			CompletionDetails: models.CompletionTokensDetails{ReasoningTokens: 250},
		},
	}
	rc.AddError(models.ErrUpstreamProvider(502, "upstream failed for alice@example.com with sk-live1234567890abcdef and Bearer tok_secret_999"))

	p.ProcessResponse(context.Background(), rc)

	if len(exp.spans) != 1 {
		t.Fatalf("exported spans = %d, want 1", len(exp.spans))
	}
	sp := exp.spans[0]
	if sp.TraceID != "4bf92f3577b34da6a3ce929d0e0e4736" || sp.ParentID != "00f067aa0ba902b7" {
		t.Fatalf("traceparent not propagated: trace=%q parent=%q", sp.TraceID, sp.ParentID)
	}
	if sp.Attributes["gen_ai.usage.cached_tokens"] != 800 {
		t.Fatalf("cached_tokens attr = %v, want 800", sp.Attributes["gen_ai.usage.cached_tokens"])
	}
	if sp.Attributes["gen_ai.usage.reasoning_tokens"] != 250 {
		t.Fatalf("reasoning_tokens attr = %v, want 250", sp.Attributes["gen_ai.usage.reasoning_tokens"])
	}
	errMsg, _ := sp.Attributes["error.message"].(string)
	for _, secret := range []string{"alice@example.com", "sk-live1234567890abcdef", "tok_secret_999"} {
		if strings.Contains(errMsg, secret) {
			t.Fatalf("span error.message leaked sensitive data %q: %q", secret, errMsg)
		}
	}
}
