package guardrails_test

import (
	"context"
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// An org's webhook check receives the caller's own dimensions and the org and
// key IDs. The caller's gateway key, key metadata and the gateway's internal
// entries stay in the gateway, and the request keeps its own metadata.
func TestOrgWebhookReceivesOnlyCallerDimensionsAndIDs(t *testing.T) {
	gatewayKey := "sk-" + strings.Repeat("g", 24)
	const keyMetadataValue = "synthetic-key-metadata-value"
	bodies := make(chan []byte, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		select {
		case bodies <- body:
		default:
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"pass":true,"score":0}`))
	}))
	t.Cleanup(srv.Close)

	raw := `{"checks":{"hook":{"enabled":true,"action":"block","confidence_threshold":0.5}}}`
	dialer, err := egress.New(egress.Options{PrivateAllow: []string{"127.0.0.0/8", "::1"}})
	if err != nil {
		t.Fatalf("loopback egress dialer: %v", err)
	}
	hook := webhook.New("hook", map[string]interface{}{"url": srv.URL}, dialer)
	p := acceptancePlugin(t, false, raw, map[string]g.Guardrail{"hook": hook})

	rc := acceptanceRC()
	defer rc.Release()
	rc.Metadata["authorization"] = "Bearer " + gatewayKey
	rc.Metadata["auth_key_id"] = "key-1"
	rc.Metadata["key_region"] = keyMetadataValue
	rc.Metadata["client_ip"] = "192.0.2.1"
	rc.Metadata["custom_tag"] = "prod"
	rc.CustomMetadataKeys = append(rc.CustomMetadataKeys, "custom_tag")

	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
		t.Fatalf("expected the request to continue, got %+v", res)
	}

	var body []byte
	select {
	case body = <-bodies:
	default:
		t.Fatal("the webhook was not called")
	}
	for _, value := range []string{gatewayKey, keyMetadataValue, "192.0.2.1"} {
		if strings.Contains(string(body), value) {
			t.Errorf("webhook payload carries %q: %s", value, body)
		}
	}
	var received struct {
		Metadata map[string]string `json:"metadata"`
	}
	if err := json.Unmarshal(body, &received); err != nil {
		t.Fatalf("decode payload: %v", err)
	}
	want := map[string]string{
		"org_id":      "synthetic-org",
		"auth_key_id": "key-1",
		"custom_tag":  "prod",
	}
	if !maps.Equal(received.Metadata, want) {
		t.Errorf("webhook metadata = %v, want %v", received.Metadata, want)
	}
	if rc.Metadata["authorization"] != "Bearer "+gatewayKey {
		t.Error("the request's own metadata was changed")
	}
}
