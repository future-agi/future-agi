package server

import (
	"context"
	"io"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/responses"
)

type stubResponsesTarget struct {
	id      string
	binding string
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
	return []byte(`{"id":"resp_next","status":"completed"}`), http.StatusOK, nil
}
func (s *stubResponsesTarget) StreamResponse(context.Context, []byte) (io.ReadCloser, int, error) {
	return nil, http.StatusOK, nil
}
func (s *stubResponsesTarget) ResponsesBinding(context.Context) string { return s.binding }

func TestResolveContinuationTarget_PinsCreatingProviderAndPreserves404(t *testing.T) {
	store := responses.NewStore(time.Hour)
	defer store.Close()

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
