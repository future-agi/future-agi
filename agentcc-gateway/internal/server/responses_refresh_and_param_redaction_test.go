package server

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/responses"
)

type stubRefreshedRetriever struct {
	body []byte
}

func (s *stubRefreshedRetriever) GetResponse(_ context.Context, _ string) ([]byte, int, error) {
	return append([]byte(nil), s.body...), 200, nil
}

func TestRefreshedStoredResponseRedactsProviderKey(t *testing.T) {
	providerKey := "pvkey-refreshed-org-secret-987654321"
	h := &Handlers{responsesStore: responses.NewStore(time.Minute)}

	initial := []byte(`{"id":"resp_refresh_1","object":"response","status":"in_progress"}`)
	refreshed := []byte(`{"id":"resp_refresh_1","object":"response","status":"completed","error":{"message":"upstream echoed ` + providerKey + `"}}`)

	c := responseContinuation{
		store:           true,
		retriever:       &stubRefreshedRetriever{body: refreshed},
		providerSecrets: []string{providerKey},
	}
	if err := h.rememberResponseErr(context.Background(), initial, "org-1", c, true, false); err != nil {
		t.Fatalf("rememberResponseErr: %v", err)
	}
	stored, err := h.responsesStore.GetErr("resp_refresh_1", "org-1")
	if err != nil || stored == nil || stored.Refresh == nil {
		t.Fatalf("expected stored response with Refresh closure, got stored=%v err=%v", stored, err)
	}

	got, err := stored.Refresh(context.Background())
	if err != nil {
		t.Fatalf("stored.Refresh: %v", err)
	}
	if strings.Contains(string(got), providerKey) {
		t.Fatalf("provider key leaked in refreshed response body: %s", string(got))
	}
	var parsed map[string]any
	if err := json.Unmarshal(got, &parsed); err != nil {
		t.Fatalf("refreshed body is not valid JSON after redaction: %v (%s)", err, string(got))
	}
}

func TestRedactParamRemovesRegisteredValue(t *testing.T) {
	registered := "cfg-registered-param-secret-123456"
	models.AddConfigSecrets(registered)

	raw := "field referencing " + registered
	got := models.RedactParam(&raw)
	if got == nil {
		t.Fatal("expected non-nil redacted param")
	}
	if strings.Contains(*got, registered) {
		t.Fatalf("registered secret leaked in RedactParam output: %q", *got)
	}
}
