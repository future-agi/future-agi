package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/responses"
)

type stubResponsesTarget struct {
	id      string
	binding string
	calls   int
}

func (s *stubResponsesTarget) ID() string { return s.id }
func (s *stubResponsesTarget) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, nil
}
func (s *stubResponsesTarget) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	return nil, nil
}
func (s *stubResponsesTarget) ListModels(context.Context) ([]models.ModelObject, error) {
	return nil, nil
}
func (s *stubResponsesTarget) Close() error { return nil }
func (s *stubResponsesTarget) CreateResponse(context.Context, []byte) ([]byte, int, error) {
	s.calls++
	return []byte(`{"id":"resp_next","status":"completed"}`), http.StatusOK, nil
}
func (s *stubResponsesTarget) StreamResponse(context.Context, []byte) (io.ReadCloser, int, error) {
	return nil, http.StatusOK, nil
}
func (s *stubResponsesTarget) ResponsesBinding(context.Context) string { return s.binding }

func TestResolveContinuationTarget_PinsCreatingProviderAndPreserves404(t *testing.T) {
	store := responses.NewStore(time.Hour)

	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	targetA := &stubResponsesTarget{id: "target-a", binding: "bind-a"}
	targetB := &stubResponsesTarget{id: "target-b", binding: "bind-b"}
	reg.RegisterProvider("target-a", targetA, []string{"gpt-4o"})
	reg.RegisterProvider("target-b", targetB, []string{"gpt-4o"})

	h := &Handlers{
		registry:       reg,
		responsesStore: store,
	}

	if _, err := store.PutWithRefreshErr("resp_from_a", "org-1", "bind-a", "target-a", []byte(`{"id":"resp_from_a"}`), nil); err != nil {
		t.Fatalf("PutWithRefreshErr: %v", err)
	}

	// Valid continuation pins to target-a and locks provider so failover/LB cannot switch to target-b.
	rc := &models.RequestContext{Model: "gpt-4o", Metadata: map[string]string{}}
	got, apiErr := h.resolveContinuationTarget(context.Background(), rc, "org-1", nil, "org-1", "resp_from_a")
	if apiErr != nil {
		t.Fatalf("resolveContinuationTarget error: %+v", apiErr)
	}
	if got == nil || got.ID() != "target-a" || rc.Provider != "target-a" || !rc.ProviderLocked {
		t.Fatalf("got provider=%v rc.Provider=%q locked=%v, want target-a locked", got, rc.Provider, rc.ProviderLocked)
	}

	// Foreign org still gets 404 response_not_found.
	rcForeign := &models.RequestContext{Model: "gpt-4o", Metadata: map[string]string{}}
	if _, err := h.resolveContinuationTarget(context.Background(), rcForeign, "org-2", nil, "org-2", "resp_from_a"); err == nil || err.Status != http.StatusNotFound || err.Code != "response_not_found" {
		t.Fatalf("foreign org err = %+v, want 404 response_not_found", err)
	}

	// Unknown ID still gets 404 response_not_found.
	rcUnknown := &models.RequestContext{Model: "gpt-4o", Metadata: map[string]string{}}
	if _, err := h.resolveContinuationTarget(context.Background(), rcUnknown, "org-1", nil, "org-1", "resp_missing"); err == nil || err.Status != http.StatusNotFound || err.Code != "response_not_found" {
		t.Fatalf("unknown ID err = %+v, want 404 response_not_found", err)
	}

	// Stored response whose creating provider is no longer registered returns clear 503 (not 404).
	if _, err := store.PutWithRefreshErr("resp_from_gone", "org-1", "bind-gone", "target-gone", []byte(`{"id":"resp_from_gone"}`), nil); err != nil {
		t.Fatalf("PutWithRefreshErr: %v", err)
	}
	rcGone := &models.RequestContext{Model: "gpt-4o", Metadata: map[string]string{}}
	if _, err := h.resolveContinuationTarget(context.Background(), rcGone, "org-1", nil, "org-1", "resp_from_gone"); err == nil || err.Status != http.StatusServiceUnavailable {
		t.Fatalf("unavailable target err = %+v, want 503", err)
	}
}

type inputGuardrailUnsupportedPlugin struct{}

func (inputGuardrailUnsupportedPlugin) Name() string  { return "input_guardrail_test" }
func (inputGuardrailUnsupportedPlugin) Priority() int { return 34 }
func (inputGuardrailUnsupportedPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(&models.APIError{
		Status:  http.StatusForbidden,
		Type:    models.ErrTypePermission,
		Code:    "input_guardrail_unsupported",
		Message: "Input guardrail cannot inspect referenced prior response history",
	})
}
func (inputGuardrailUnsupportedPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func TestCreateResponse_PrePluginGuardrailRefusalPrecedesContinuationLookup(t *testing.T) {
	store := responses.NewStore(time.Hour)
	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	target := &stubResponsesTarget{id: "target-a", binding: "bind-a"}
	reg.RegisterProvider("target-a", target, []string{"gpt-4o"})

	body := `{"model":"gpt-4o","input":"plain native","previous_response_id":"missing-prior"}`

	// With an enforcing input guardrail pre-plugin, 403 input_guardrail_unsupported
	// must win over 404 response_not_found for an unknown previous_response_id.
	hBlocked := NewHandlers(reg, pipeline.NewEngine(inputGuardrailUnsupportedPlugin{}), 1<<20, 5*time.Second, 10*time.Second, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, nil)
	hBlocked.responsesStore = store
	reqBlocked := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
	wBlocked := httptest.NewRecorder()
	hBlocked.CreateResponse(wBlocked, reqBlocked)
	if wBlocked.Code != http.StatusForbidden || !strings.Contains(wBlocked.Body.String(), "input_guardrail_unsupported") {
		t.Fatalf("status=%d body=%s, want 403 input_guardrail_unsupported", wBlocked.Code, wBlocked.Body.String())
	}
	if target.calls != 0 {
		t.Fatalf("upstream calls=%d, want 0", target.calls)
	}

	// Without a pre-plugin refusal, unknown previous_response_id still fails
	// with 404 response_not_found before any upstream dispatch.
	hAllowed := NewHandlers(reg, pipeline.NewEngine(), 1<<20, 5*time.Second, 10*time.Second, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, nil)
	hAllowed.responsesStore = store
	reqAllowed := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
	wAllowed := httptest.NewRecorder()
	hAllowed.CreateResponse(wAllowed, reqAllowed)
	if wAllowed.Code != http.StatusNotFound || !strings.Contains(wAllowed.Body.String(), "response_not_found") {
		t.Fatalf("status=%d body=%s, want 404 response_not_found", wAllowed.Code, wAllowed.Body.String())
	}
	if target.calls != 0 {
		t.Fatalf("upstream calls=%d, want 0", target.calls)
	}
}
