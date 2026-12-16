package ratelimit

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
)

func TestErrorCategoryInRateLimitLogBatch(t *testing.T) {
	var mu sync.Mutex
	var entries []map[string]any
	webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var batch struct {
			Logs []map[string]any `json:"logs"`
		}
		if err := json.NewDecoder(r.Body).Decode(&batch); err != nil {
			t.Errorf("decode log batch: %v", err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		mu.Lock()
		entries = append(entries, batch.Logs...)
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(webhook.Close)

	rp := New(config.RateLimitConfig{Enabled: true}, nil, nil)
	t.Cleanup(rp.Stop)
	lp := logging.New(config.RequestLoggingConfig{Enabled: true, BufferSize: 16, Workers: 1}, nil)
	lp.SetFlusher(logging.NewLogFlusher(webhook.URL, "", time.Hour, 100))
	engine := pipeline.NewEngine(rp, lp)

	send := func(id string) error {
		// Use the r7 org-limit request setup: the handler's org RPM stamp
		// grants one request before the real limiter refuses the next one.
		seed := r7RC("org-a", "k1", "gpt-4o-mini")
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Model, rc.Request = seed.Model, seed.Request
		maps.Copy(rc.Metadata, seed.Metadata)
		rc.RequestID, rc.StartTime = id, time.Now()
		rc.Provider = "openai"
		rc.Metadata[metaOrgRPM] = "1"
		return engine.Process(context.Background(), rc, func(_ context.Context, rc *models.RequestContext) error {
			rc.Response = &models.ChatCompletionResponse{}
			return nil
		})
	}
	const admittedID, refusedID = "req_rate_limit_admitted", "req_rate_limit_refused"
	admittedErr := send(admittedID)
	refusedErr := send(refusedID)
	lp.Close()

	if admittedErr != nil {
		t.Fatalf("first request was not admitted: %v", admittedErr)
	}
	var apiErr *models.APIError
	if !errors.As(refusedErr, &apiErr) || apiErr.Status != http.StatusTooManyRequests || apiErr.Code != "rate_limit_exceeded" {
		t.Fatalf("second request error = %v, want 429 rate_limit_exceeded", refusedErr)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(entries) != 2 {
		t.Fatalf("the log webhook got %d entries, want 2", len(entries))
	}
	if entry := entries[0]; entry["request_id"] != admittedID || entry["status_code"] != float64(http.StatusOK) {
		t.Fatalf("first entry request_id=%v status_code=%v, want %s 200", entry["request_id"], entry["status_code"], admittedID)
	}
	if got, present := entries[0]["error_category"]; present {
		t.Errorf("admitted log entry error_category = %v, want omitted", got)
	}
	entry := entries[1]
	if entry["request_id"] != refusedID || entry["status_code"] != float64(http.StatusTooManyRequests) || entry["error_code"] != "rate_limit_exceeded" {
		t.Fatalf("second entry request_id=%v status_code=%v error_code=%v, want %s 429 rate_limit_exceeded",
			entry["request_id"], entry["status_code"], entry["error_code"], refusedID)
	}
	if got := entry["error_category"]; got != "rate_limit" {
		t.Errorf("rate limiter log batch error_category = %v, want rate_limit", got)
	}
}
