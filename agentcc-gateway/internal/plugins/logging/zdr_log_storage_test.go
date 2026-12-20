package logging

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestLogStorageModeOffShipsZeroBodiesAndKeepsRequestMeteringMetadata(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-zdr", &tenant.OrgConfig{
		Privacy: &tenant.PrivacyConfig{
			ContentMode:           "full",
			GatewayLogStorageMode: "off",
		},
	})
	store.Set("org-raw", &tenant.OrgConfig{
		Privacy: &tenant.PrivacyConfig{
			ContentMode:           "full",
			GatewayLogStorageMode: "raw_050",
		},
	})

	var (
		mu         sync.Mutex
		rawBodies  []string
		gotEntries = map[string]logEntry{}
	)
	wh := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		var payload logFlushPayload
		_ = json.Unmarshal(b, &payload)
		mu.Lock()
		rawBodies = append(rawBodies, string(b))
		for _, entry := range payload.Logs {
			gotEntries[entry.RequestID] = entry
		}
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer wh.Close()

	cfg := enabledCfg()
	cfg.IncludeBodies = true
	p := New(cfg, store)
	flusher := NewLogFlusher(wh.URL, "", 50*time.Millisecond, 10)
	p.SetFlusher(flusher)

	// ZDR OFF org: even with ContentMode == "full" and bodies/headers/errors present,
	// ZERO bodies/headers/errors/prompts ever leave the gateway, while body-free
	// accounting metadata is retained so GATEWAY_REQUEST metering continues.
	rcOff := newRC()
	rcOff.RequestID = "req-zdr-off"
	rcOff.Metadata[tenant.MetadataKeyOrgID] = "org-zdr"
	rcOff.Privacy.ContentMode = models.ContentModeFull
	rcOff.RequestHeaders = http.Header{"X-Secret-Header": []string{"super-secret-header-val"}}
	rcOff.Request = &models.ChatCompletionRequest{
		Model:    "gpt-6.2-sol",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"sensitive ZDR prompt"`)}},
	}
	rcOff.Response = &models.ChatCompletionResponse{
		ID:    "resp-zdr",
		Model: "gpt-6.2-sol",
		Choices: []models.Choice{{
			Message: models.Message{Role: "assistant", Content: json.RawMessage(`"sensitive ZDR reply"`)},
		}},
	}
	rcOff.Errors = append(rcOff.Errors, &models.APIError{Status: http.StatusBadGateway, Code: "upstream_error", Message: "sensitive api error text"})
	rcOff.GuardrailResults = append(rcOff.GuardrailResults, models.GuardrailResult{
		Name: "pii", Action: "warn", Message: "sensitive guardrail quote",
	})
	rcOff.Metadata[guardrailWarningsMetadata] = "pii: sensitive guardrail quote"
	rcOff.AddAttempt(models.Attempt{
		Kind:         models.AttemptPrimary,
		Provider:     "openai",
		Model:        "gpt-6.2-sol",
		ErrorClass:   models.ErrClassRateLimited,
		ErrorMessage: "sensitive upstream prompt quote",
		StartedAt:    time.Now(),
	})
	p.ProcessResponse(context.Background(), rcOff)

	// Paid storage ON org: full request/response bodies ARE shipped normally.
	rcOn := newRC()
	rcOn.RequestID = "req-raw-on"
	rcOn.Metadata[tenant.MetadataKeyOrgID] = "org-raw"
	rcOn.Privacy.ContentMode = models.ContentModeFull
	rcOn.Request = &models.ChatCompletionRequest{
		Model:    "gpt-6.2-sol",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"logged prompt"`)}},
	}
	p.ProcessResponse(context.Background(), rcOn)

	flusher.Close(context.Background())

	mu.Lock()
	defer mu.Unlock()

	joined := strings.Join(rawBodies, "\n")
	for _, forbidden := range []string{"sensitive ZDR prompt", "sensitive ZDR reply", "super-secret-header-val", "sensitive upstream prompt quote", "sensitive api error text", "sensitive guardrail quote"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("ZDR OFF leaked %q into webhook payload: %s", forbidden, joined)
		}
	}

	zdrEntry, ok := gotEntries["req-zdr-off"]
	if !ok {
		t.Fatalf("expected body-free accounting entry for req-zdr-off so GATEWAY_REQUEST metering continues; got %v", gotEntries)
	}
	if len(zdrEntry.RequestBody) != 0 || len(zdrEntry.ResponseBody) != 0 || len(zdrEntry.RequestHeaders) != 0 {
		t.Fatalf("ZDR OFF entry carried bodies/headers: req=%s resp=%s hdr=%s", zdrEntry.RequestBody, zdrEntry.ResponseBody, zdrEntry.RequestHeaders)
	}
	if zdrEntry.ErrorMessage != "" {
		t.Fatalf("ZDR OFF entry carried error_message=%q", zdrEntry.ErrorMessage)
	}
	if zdrEntry.ContentMode != string(models.ContentModeNone) {
		t.Fatalf("ZDR OFF content_mode=%q, want none", zdrEntry.ContentMode)
	}
	if zdrEntry.Metadata["gateway_log_storage_mode"] != "off" {
		t.Fatalf("ZDR OFF metadata.gateway_log_storage_mode=%q, want off", zdrEntry.Metadata["gateway_log_storage_mode"])
	}

	rawEntry, ok := gotEntries["req-raw-on"]
	if !ok {
		t.Fatalf("expected req-raw-on entry; got %v", gotEntries)
	}
	if !strings.Contains(string(rawEntry.RequestBody), "logged prompt") {
		t.Fatalf("expected raw_050 entry to carry request body; got %s", rawEntry.RequestBody)
	}
}

// OME-1480 / OME-1805: Defense-in-depth inside LogFlusher.EnqueueRequest:
// even when called directly with IncludeBodies=true, rc.Privacy.LogStorageDisabled()
// strips bodies/headers/errors/guardrail quotes before buffering.
func TestFlusherHonorsLogStorageDisabledDefenseInDepth(t *testing.T) {
	var (
		mu      sync.Mutex
		payload logFlushPayload
		rawBody string
	)
	wh := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		rawBody = string(b)
		_ = json.Unmarshal(b, &payload)
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer wh.Close()

	flusher := NewLogFlusher(wh.URL, "", 50*time.Millisecond, 10)
	rc := newRC()
	rc.RequestID = "req-direct-flusher-zdr"
	rc.Privacy = models.Privacy{
		ContentMode:           models.ContentModeFull,
		GatewayLogStorageMode: models.LogStorageModeOff,
	}
	rec := TraceRecord{
		RequestID:      rc.RequestID,
		Timestamp:      time.Now().UTC(),
		Model:          "gpt-6.2-sol",
		Provider:       "openai",
		StatusCode:     200,
		ErrorMessage:   "secret-flusher-error",
		RequestBody:    &models.ChatCompletionRequest{Model: "gpt-6.2-sol", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"secret-flusher-prompt"`)}}},
		RequestHeaders: http.Header{"X-Secret": []string{"secret-flusher-header"}},
		Metadata:       map[string]string{guardrailWarningsMetadata: "secret-guardrail-warn"},
	}
	flusher.EnqueueRequest(rec, rc, LogEntryOptions{IncludeBodies: true, ContentMode: models.ContentModeFull})
	flusher.Close(context.Background())

	mu.Lock()
	defer mu.Unlock()
	for _, secret := range []string{"secret-flusher-error", "secret-flusher-prompt", "secret-flusher-header", "secret-guardrail-warn"} {
		if strings.Contains(rawBody, secret) {
			t.Fatalf("flusher leaked %q when LogStorageDisabled=true: %s", secret, rawBody)
		}
	}
	if len(payload.Logs) != 1 || payload.Logs[0].ContentMode != string(models.ContentModeNone) || payload.Logs[0].Metadata["gateway_log_storage_mode"] != "off" {
		t.Fatalf("unexpected flusher payload: %+v", payload.Logs)
	}
}
