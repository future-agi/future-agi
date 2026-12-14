package logging

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Content markers that must never appear in the request logs the gateway
// ships while an org's Gateway log storage mode is OFF (OME-2661).
const (
	promptSecret     = "prompt-secret-7c1e"
	completionSecret = "completion-secret-91ab"
	headerSecret     = "header-secret-4d2f"
	errorSecret      = "error-secret-0e5a"
	guardrailSecret  = "guardrail-secret-b3c8"
)

// rawWebhook records every request body the flusher sends, as raw bytes, so a
// test sees exactly what leaves the gateway.
type rawWebhook struct {
	*httptest.Server
	mu     sync.Mutex
	bodies []string
}

func newRawWebhook(t *testing.T) *rawWebhook {
	t.Helper()
	wh := &rawWebhook{}
	wh.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		wh.mu.Lock()
		wh.bodies = append(wh.bodies, string(b))
		wh.mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(wh.Close)
	return wh
}

func (wh *rawWebhook) sent() string {
	wh.mu.Lock()
	defer wh.mu.Unlock()
	return strings.Join(wh.bodies, "\n")
}

// contentRC is a failed-guardrail chat request whose every content-bearing
// field holds a marker.
func contentRC(orgID string) *models.RequestContext {
	rc := newRC()
	rc.Metadata[tenant.MetadataKeyOrgID] = orgID
	rc.Request = &models.ChatCompletionRequest{
		Model:    "gpt-4",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + promptSecret + `"`)}},
	}
	rc.Response = &models.ChatCompletionResponse{
		Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"` + completionSecret + `"`)}}},
		Usage:   &models.Usage{PromptTokens: 11, CompletionTokens: 7, TotalTokens: 18},
	}
	rc.RequestHeaders = http.Header{"X-Customer-Note": []string{headerSecret}}
	rc.Errors = append(rc.Errors, &models.APIError{Status: http.StatusBadRequest, Code: "content_blocked", Message: errorSecret})
	rc.GuardrailResults = []models.GuardrailResult{{Name: "pii", Score: 0.9, Threshold: 0.5, Action: "block", Message: guardrailSecret}}
	return rc
}

func storeWithMode(orgID, mode string) *tenant.Store {
	s := tenant.NewStore()
	s.Set(orgID, &tenant.OrgConfig{Privacy: &tenant.PrivacyConfig{GatewayLogStorageMode: mode}})
	return s
}

// sendThroughWebhook runs one request through the plugin with bodies on
// (content_mode full) and returns what the webhook received.
func sendThroughWebhook(t *testing.T, store *tenant.Store, rc *models.RequestContext) string {
	t.Helper()
	_, restore := installCapturingLogger()
	defer restore()
	wh := newRawWebhook(t)
	f := NewLogFlusher(wh.URL, "secret", time.Hour, 100)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go f.Run(ctx)
	cfg := enabledCfg()
	cfg.IncludeBodies = true
	p := New(cfg, store)
	p.SetFlusher(f)
	p.ProcessResponse(context.Background(), rc)
	p.Close()
	return wh.sent()
}

var allSecrets = []string{promptSecret, completionSecret, headerSecret, errorSecret, guardrailSecret}

func TestStorageModeOff_WebhookBatchCarriesNoContent(t *testing.T) {
	sent := sendThroughWebhook(t, storeWithMode("org-off", tenant.GatewayLogStorageOff), contentRC("org-off"))
	if sent == "" {
		t.Fatal("the webhook received nothing: metrics must still be shipped with storage OFF")
	}
	for _, secret := range allSecrets {
		if strings.Contains(sent, secret) {
			t.Errorf("webhook batch carries %q with Gateway log storage OFF:\n%s", secret, sent)
		}
	}
	var payload logFlushPayload
	if err := json.Unmarshal([]byte(sent), &payload); err != nil || len(payload.Logs) != 1 {
		t.Fatalf("webhook payload = %s (err %v), want one log", sent, err)
	}
	got := payload.Logs[0]
	if got.Model != "gpt-4" || got.Provider != "openai" || got.TotalTokens != 18 || got.StatusCode != http.StatusBadRequest || !got.IsError {
		t.Errorf("metrics not kept: %+v", got)
	}
	if len(got.RequestBody) != 0 || len(got.ResponseBody) != 0 || len(got.RequestHeaders) != 0 || got.ErrorMessage != "" {
		t.Errorf("content fields not empty: %+v", got)
	}
	if !strings.Contains(string(got.GuardrailResults), `"pii"`) {
		t.Errorf("guardrail names and actions should be kept, got %s", got.GuardrailResults)
	}
	if got.Metadata["log_content_withheld"] != "true" {
		t.Errorf("metadata = %v, want log_content_withheld=true", got.Metadata)
	}
}

func TestStorageMode_OnlyOffAndUnknownWithholdContent(t *testing.T) {
	for _, tc := range []struct {
		mode     string
		withheld bool
	}{
		{"", false},
		{tenant.GatewayLogStorageRaw050, false},
		{tenant.GatewayLogStorageObserve100, false},
		{tenant.GatewayLogStorageOff, true},
		{"OFF ", true}, // not a known mode: fails closed
		{"bogus", true},
	} {
		t.Run(fmt.Sprintf("mode=%q", tc.mode), func(t *testing.T) {
			sent := sendThroughWebhook(t, storeWithMode("org-1", tc.mode), contentRC("org-1"))
			if got := !strings.Contains(sent, promptSecret); got != tc.withheld {
				t.Errorf("withheld = %v, want %v; sent:\n%s", got, tc.withheld, sent)
			}
		})
	}
}

func TestStorageModeOff_OtherOrgsAndNoConfigKeepContent(t *testing.T) {
	store := storeWithMode("org-off", tenant.GatewayLogStorageOff)
	if sent := sendThroughWebhook(t, store, contentRC("org-other")); !strings.Contains(sent, promptSecret) {
		t.Errorf("an org without a storage mode lost its bodies:\n%s", sent)
	}
	if sent := sendThroughWebhook(t, nil, contentRC("org-off")); !strings.Contains(sent, promptSecret) {
		t.Errorf("a gateway without a tenant store lost bodies:\n%s", sent)
	}
}

func TestStorageModeOff_EmittedTraceCarriesNoContent(t *testing.T) {
	handler, restore := installCapturingLogger()
	defer restore()
	cfg := enabledCfg()
	cfg.IncludeBodies = true
	p := New(cfg, storeWithMode("org-off", tenant.GatewayLogStorageOff))
	p.ProcessResponse(context.Background(), contentRC("org-off"))
	p.Close()

	found := false
	for i := 0; i < handler.count(); i++ {
		rec := handler.get(i)
		if rec.Message != "request.trace" {
			continue
		}
		found = true
		var b strings.Builder
		rec.Attrs(func(a slog.Attr) bool {
			fmt.Fprintf(&b, "%s=%v ", a.Key, a.Value.Any())
			return true
		})
		for _, secret := range allSecrets {
			if strings.Contains(b.String(), secret) {
				t.Errorf("emitted trace carries %q with storage OFF: %s", secret, b.String())
			}
		}
	}
	if !found {
		t.Fatal("no request.trace record was emitted")
	}
}

func TestWithholdContent_DoesNotMutateSharedGuardrailResults(t *testing.T) {
	shared := []models.GuardrailResult{{Name: "pii", Message: guardrailSecret}}
	rec := TraceRecord{GuardrailResults: shared}
	withholdContent(&rec)
	if shared[0].Message != guardrailSecret {
		t.Error("withholdContent cleared the message in a slice it does not own")
	}
	if rec.GuardrailResults[0].Message != "" || rec.GuardrailResults[0].Name != "pii" {
		t.Errorf("record guardrail results = %+v", rec.GuardrailResults)
	}
}
