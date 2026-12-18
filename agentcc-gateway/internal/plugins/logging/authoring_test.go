package logging

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/redis/go-redis/v9"
)

func TestAuthoringUnavailableFailsClosedEvenWhenLoggingDisabled(t *testing.T) {
	p := New(config.RequestLoggingConfig{}, nil)
	rc := &models.RequestContext{Metadata: map[string]string{"key_type": "internal", "auth_key_id": "harness_authoring_test"}}
	if p.ProcessRequest(context.Background(), rc).Error == nil {
		t.Fatal("unmetered authoring admitted")
	}
	rc.Metadata["auth_key_id"] = "simulator"
	if p.ProcessRequest(context.Background(), rc).Error != nil {
		t.Fatal("simulator was refused")
	}
}

func TestAuthoringQueueSurvivesFailedDeliveryAndGatewayRestart(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	rdb := redis.NewClient(&redis.Options{Addr: addr})
	defer rdb.Close()
	ctx := context.Background()
	prefix := "test:authoring:" + time.Now().Format("150405.000000000") + ":"
	var status atomic.Int32
	status.Store(500)
	var received []logEntry
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Webhook-Secret") != "test-secret" {
			t.Error("missing server authentication")
		}
		if status.Load() != 200 {
			w.WriteHeader(int(status.Load()))
			return
		}
		var payload logFlushPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Error(err)
		}
		received = append(received, payload.Logs...)
		w.WriteHeader(200)
	}))
	defer hook.Close()
	o := NewAuthoringOutbox(rdb, prefix, hook.URL, "test-secret")
	defer rdb.Del(ctx, o.queue)
	p := New(config.RequestLoggingConfig{}, nil) // accounting is independent of trace logging
	p.SetAuthoringOutbox(o)
	rc := &models.RequestContext{RequestID: "server-id", StartTime: time.Now(), Model: "gemini-3.7-flash", UserID: "private-user", TraceID: "private-trace", Metadata: map[string]string{"key_type": "internal", "auth_key_id": "harness_authoring_test", "secret": "private-content"}, Response: &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100, TotalTokens: 1100}}}
	if err := p.ProcessRequest(ctx, rc).Error; err != nil {
		t.Fatal(err)
	}
	if err := p.ProcessResponse(ctx, rc).Error; err != nil {
		t.Fatal(err)
	}
	saved, err := rdb.HGet(ctx, o.queue, "server-id").Result()
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(saved, "private-") {
		t.Fatal("private content reached billing evidence")
	}
	for range 5 {
		o.Flush(ctx)
	}
	if rdb.HLen(ctx, o.queue).Val() != 1 {
		t.Fatal("failed webhook discarded evidence")
	}
	// Recreate the process-side object; the usage stays in Redis.
	o = NewAuthoringOutbox(rdb, prefix, hook.URL, "test-secret")
	status.Store(200)
	o.Flush(ctx)
	if len(received) != 1 || received[0].PromptTokens != 1000 || received[0].AuthKeyID != "harness_authoring_test" {
		t.Fatalf("incorrect billing evidence: %+v", received)
	}
	if rdb.HLen(ctx, o.queue).Val() != 0 {
		t.Fatal("acknowledged evidence not removed")
	}
	o.Flush(ctx)
	if len(received) != 1 {
		t.Fatal("delivered again after acknowledgement")
	}
}

func TestRejectedAuthoringRecordDoesNotBlockOtherUsage(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	rdb := redis.NewClient(&redis.Options{Addr: addr})
	defer rdb.Close()
	ctx := context.Background()
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload logFlushPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Error(err)
		}
		if payload.Logs[0].RequestID == "rejected" {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer hook.Close()
	o := NewAuthoringOutbox(rdb, "test:authoring:"+time.Now().Format("150405.000000000")+":", hook.URL, "secret")
	defer rdb.Del(ctx, o.queue)
	for _, id := range []string{"rejected", "accepted"} {
		if err := o.Put(TraceRecord{RequestID: id, PromptTokens: 100}); err != nil {
			t.Fatal(err)
		}
	}
	o.Flush(ctx)
	if !rdb.HExists(ctx, o.queue, "rejected").Val() || rdb.HExists(ctx, o.queue, "accepted").Val() {
		t.Fatal("rejected evidence was dropped or valid evidence was held back")
	}
	// The kept record is visible to operators, not retried silently.
	gauges := map[string]float64{}
	for _, family := range o.Metrics() {
		gauges[family.Name] = family.Samples[0].Value
	}
	if gauges["agentcc_authoring_outbox_queued"] != 1 || gauges["agentcc_authoring_outbox_rejected"] != 1 || gauges["agentcc_authoring_outbox_unpersisted"] != 0 {
		t.Fatalf("outbox metrics = %v", gauges)
	}
}

func TestAuthoringOutboxMetricsStartAtZero(t *testing.T) {
	o := NewAuthoringOutbox(nil, "test:", "http://control-plane.invalid", "secret")
	for _, family := range o.Metrics() {
		if family.Type != "gauge" || len(family.Samples) != 1 || family.Samples[0].Value != 0 {
			t.Fatalf("%s = %+v", family.Name, family)
		}
	}
}

// The gateway's shutdown calls CloseContext, not Close, so the last delivery
// of queued authoring usage must happen there, within the caller's deadline.
func TestCloseContextDeliversQueuedAuthoringUsage(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	rdb := redis.NewClient(&redis.Options{Addr: addr})
	defer rdb.Close()
	ctx := context.Background()
	var delivered atomic.Int32
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload logFlushPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Error(err)
		}
		delivered.Add(int32(len(payload.Logs)))
		w.WriteHeader(http.StatusOK)
	}))
	defer hook.Close()
	o := NewAuthoringOutbox(rdb, "test:authoring:"+time.Now().Format("150405.000000000")+":", hook.URL, "secret")
	defer rdb.Del(ctx, o.queue)
	if err := o.Put(TraceRecord{RequestID: "at-shutdown", PromptTokens: 100}); err != nil {
		t.Fatal(err)
	}
	p := New(config.RequestLoggingConfig{}, nil)
	p.SetAuthoringOutbox(o)
	closeCtx, cancel := context.WithTimeout(ctx, shutdownFlushTimeout)
	defer cancel()
	p.CloseContext(closeCtx)
	if delivered.Load() != 1 || rdb.HLen(ctx, o.queue).Val() != 0 {
		t.Fatalf("shutdown left authoring usage undelivered: delivered=%d queued=%d", delivered.Load(), rdb.HLen(ctx, o.queue).Val())
	}
}
