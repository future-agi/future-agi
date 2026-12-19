package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestTelemetryDropsHandlerRequiresAdminAuthAndReportsDrops(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", "test-admin-token")
	s := &Server{
		cfg: &config.Config{
			Admin: config.AdminConfig{Token: "test-admin-token"},
		},
	}
	s.SetTelemetryDropSources(func() int64 { return 17 })
	s.SetOTelDropSource(func() int64 { return 29 })

	// Unauthenticated request must be refused.
	reqNoAuth := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
	recNoAuth := httptest.NewRecorder()
	s.telemetryDropsHandler(recNoAuth, reqNoAuth)
	if recNoAuth.Code != http.StatusUnauthorized && recNoAuth.Code != http.StatusForbidden {
		t.Fatalf("unauthenticated status = %d, want 401/403", recNoAuth.Code)
	}

	// Admin token returns dropped counter.
	reqAuth := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
	reqAuth.Header.Set("Authorization", "Bearer test-admin-token")
	recAuth := httptest.NewRecorder()
	s.telemetryDropsHandler(recAuth, reqAuth)
	if recAuth.Code != http.StatusOK {
		t.Fatalf("authenticated status = %d, want 200", recAuth.Code)
	}
	var body map[string]int64
	if err := json.NewDecoder(recAuth.Body).Decode(&body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if got := body["log_flusher_dropped_records"]; got != 17 {
		t.Fatalf("log_flusher_dropped_records = %d, want 17", got)
	}
	if got := body["otel_spans_dropped"]; got != 29 {
		t.Fatalf("otel_spans_dropped = %d, want 29", got)
	}
}

func TestTelemetryDropsReportsZeroOTelDropsWhenUnwired(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", "test-admin-token")
	s := &Server{
		cfg: &config.Config{
			Admin: config.AdminConfig{Token: "test-admin-token"},
		},
	}
	req := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec := httptest.NewRecorder()
	s.telemetryDropsHandler(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var body map[string]int64
	if err := json.NewDecoder(rec.Body).Decode(&body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	got, ok := body["otel_spans_dropped"]
	if !ok || got != 0 {
		t.Fatalf("otel_spans_dropped = %d (present=%t), want 0 and present", got, ok)
	}
}

func TestOTelSpansDroppedCounterRenders(t *testing.T) {
	r := metrics.NewRegistry()
	var dropped int64 = 5
	r.RegisterCounterFunc(
		"agentcc_otel_spans_dropped_total",
		"Total OTel trace spans dropped by the gateway exporter",
		func() int64 { return dropped },
	)
	out := r.Render()
	if !strings.Contains(out, "# TYPE agentcc_otel_spans_dropped_total counter") {
		t.Fatalf("metric type line missing:\n%s", out)
	}
	if !strings.Contains(out, "agentcc_otel_spans_dropped_total 5\n") {
		t.Fatalf("metric sample missing:\n%s", out)
	}
	dropped = 9
	if out = r.Render(); !strings.Contains(out, "agentcc_otel_spans_dropped_total 9\n") {
		t.Fatalf("metric is not read at scrape time:\n%s", out)
	}
}

func TestTelemetryDropsMountedOnAdminRouter(t *testing.T) {
	const adminToken = "synthetic-telemetry-drops-admin-token-0123"
	const customerKey = "sk-agentcc-customer-non-admin-0123456789"

	startServer := func(t *testing.T, adminListenAddr string) (*Server, string, string) {
		t.Helper()
		cfg := config.DefaultConfig()
		cfg.Server.Host = "127.0.0.1"
		cfg.Server.Port = freePort(t)
		cfg.Admin.Token = adminToken
		cfg.Admin.ListenAddr = adminListenAddr
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{
			{Name: "customer", Key: customerKey, KeyType: "byok", Metadata: map[string]string{"org_id": "org-a"}},
		}
		if err := cfg.Validate(); err != nil {
			t.Fatalf("config.Validate: %v", err)
		}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatalf("NewRegistry: %v", err)
		}
		srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
		srv.SetTelemetryDropSources(func() int64 { return 23 })

		started := make(chan error, 1)
		go func() { started <- srv.Start() }()
		deadline := time.Now().Add(10 * time.Second)
		var publicAddr, adminAddr string
		for {
			srv.lifecycle.Lock()
			publicAddr = srv.listenAddrs["http"]
			adminAddr = srv.listenAddrs["admin"]
			srv.lifecycle.Unlock()
			if srv.ready.Load() && publicAddr != "" && (adminListenAddr == "" || adminAddr != "") {
				break
			}
			select {
			case err := <-started:
				t.Fatalf("Start returned before ready: %v", err)
			default:
			}
			if time.Now().After(deadline) {
				t.Fatal("gateway not ready before deadline")
			}
			time.Sleep(5 * time.Millisecond)
		}
		t.Cleanup(func() {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := srv.Shutdown(ctx); err != nil {
				t.Errorf("Shutdown: %v", err)
			}
			<-started
		})
		adminURL := ""
		if adminAddr != "" {
			adminURL = "http://" + adminAddr
		}
		return srv, "http://" + publicAddr, adminURL
	}

	t.Run("dedicated admin listener separates route from public router", func(t *testing.T) {
		srv, publicURL, adminURL := startServer(t, "127.0.0.1:0")

		for _, rt := range srv.router.Routes() {
			if rt.Pattern == "/-/telemetry-drops" {
				t.Fatalf("public router must not mount /-/telemetry-drops when admin.listen_addr is set")
			}
		}
		foundOnAdmin := false
		for _, rt := range srv.adminRouter.Routes() {
			if rt.Method == http.MethodGet && rt.Pattern == "/-/telemetry-drops" {
				foundOnAdmin = true
				break
			}
		}
		if !foundOnAdmin {
			t.Fatalf("adminRouter did not mount GET /-/telemetry-drops")
		}

		// Public listener rejects unauthenticated, customer key, and even admin token requests.
		for _, bearer := range []string{"", customerKey, adminToken} {
			code, _ := doAdminTestRequest(t, http.MethodGet, publicURL+"/-/telemetry-drops", bearer)
			if code != http.StatusNotFound && code != http.StatusForbidden && code != http.StatusUnauthorized {
				t.Fatalf("public GET /-/telemetry-drops (bearer=%t) = %d, want rejection (404/403/401)", bearer != "", code)
			}
		}

		// Admin listener rejects unauthenticated and non-admin requests, allows valid admin token.
		for _, bearer := range []string{"", customerKey} {
			code, _ := doAdminTestRequest(t, http.MethodGet, adminURL+"/-/telemetry-drops", bearer)
			if code != http.StatusUnauthorized && code != http.StatusForbidden {
				t.Fatalf("admin GET /-/telemetry-drops (non-admin) = %d, want 401/403", code)
			}
		}
		code, body := doAdminTestRequest(t, http.MethodGet, adminURL+"/-/telemetry-drops", adminToken)
		if code != http.StatusOK {
			t.Fatalf("admin GET /-/telemetry-drops = %d (body=%s), want 200", code, string(body))
		}
		var payload map[string]int64
		if err := json.Unmarshal(body, &payload); err != nil {
			t.Fatalf("decode admin response: %v", err)
		}
		if payload["log_flusher_dropped_records"] != 23 {
			t.Fatalf("log_flusher_dropped_records = %d, want 23", payload["log_flusher_dropped_records"])
		}
	})

	t.Run("shared listener still enforces admin auth", func(t *testing.T) {
		_, publicURL, _ := startServer(t, "")
		for _, bearer := range []string{"", customerKey} {
			code, _ := doAdminTestRequest(t, http.MethodGet, publicURL+"/-/telemetry-drops", bearer)
			if code != http.StatusUnauthorized && code != http.StatusForbidden {
				t.Fatalf("GET /-/telemetry-drops (non-admin) = %d, want 401/403", code)
			}
		}
		code, body := doAdminTestRequest(t, http.MethodGet, publicURL+"/-/telemetry-drops", adminToken)
		if code != http.StatusOK {
			t.Fatalf("GET /-/telemetry-drops (admin) = %d (body=%s), want 200", code, string(body))
		}
		var payload map[string]int64
		if err := json.Unmarshal(body, &payload); err != nil {
			t.Fatalf("decode response: %v", err)
		}
		if payload["log_flusher_dropped_records"] != 23 {
			t.Fatalf("log_flusher_dropped_records = %d, want 23", payload["log_flusher_dropped_records"])
		}
	})
}

func TestTelemetryDropsReportsSpoolEvictedRecordsWithPrometheusDisabled(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset: a synthetic Redis is required")
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	rdbClient, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db})
	if err != nil {
		t.Fatal(err)
	}
	prefix := "telemetrydrops:" + strconv.FormatInt(time.Now().UnixNano(), 10) + ":"
	t.Cleanup(func() {
		ctx := context.Background()
		if keys, _ := rdbClient.Redis().Keys(ctx, prefix+"*").Result(); len(keys) > 0 {
			rdbClient.Redis().Del(ctx, keys...)
		}
		rdbClient.Close()
	})

	spoolKey := logspool.MACKey("synthetic-telemetry-spool-key", "")
	now := time.Now().UTC()

	// Webhook returns plain 400 (non-permanent refusal) so flush spools immediately.
	wh := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
	}))
	defer wh.Close()

	// Measure the exact serialized size of a 3-record spooled batch via an unbounded probe spool.
	probePrefix := prefix + "probe:"
	t.Cleanup(func() {
		ctx := context.Background()
		if keys, _ := rdbClient.Redis().Keys(ctx, probePrefix+"*").Result(); len(keys) > 0 {
			rdbClient.Redis().Del(ctx, keys...)
		}
	})
	probeStore := logspool.NewStore(rdbClient, probePrefix, "monthly", 0)
	probeFlusher := loggingplugin.NewLogFlusher(wh.URL, "synthetic-secret", 15*time.Millisecond, 100)
	probeFlusher.SetSpool(probeStore, spoolKey)
	probeCtx, cancelProbe := context.WithCancel(context.Background())
	probeDone := make(chan struct{})
	go func() {
		defer close(probeDone)
		probeFlusher.Run(probeCtx)
	}()
	for _, id := range []string{"td-1", "td-2", "td-3"} {
		probeFlusher.Enqueue(loggingplugin.TraceRecord{
			RequestID: id,
			Timestamp: now,
			Model:     "gpt-5",
			Metadata:  map[string]string{"cost": "0.25", "key_org_id": "org-a"},
		})
	}
	probeDeadline := time.Now().Add(5 * time.Second)
	for {
		if st, err := probeStore.Stats(context.Background()); err == nil && st.Pending == 1 {
			break
		}
		if time.Now().After(probeDeadline) {
			t.Fatal("timed out waiting for probe batch to spool")
		}
		time.Sleep(10 * time.Millisecond)
	}
	probeCloseCtx, cancelProbeClose := context.WithTimeout(context.Background(), 2*time.Second)
	probeFlusher.Close(probeCloseCtx)
	cancelProbeClose()
	cancelProbe()
	<-probeDone
	probeAll, err := probeStore.All(context.Background())
	if err != nil || len(probeAll) != 1 || probeAll[0].Batch == nil {
		t.Fatalf("probeStore.All = %d batches, err=%v", len(probeAll), err)
	}
	rawSample, err := json.Marshal(probeAll[0].Batch)
	if err != nil {
		t.Fatal(err)
	}

	// Tiny maxBytes holds batch 1 (3 records), so batch 2 evicts batch 1.
	store := logspool.NewStore(rdbClient, prefix, "monthly", int64(len(rawSample))+64)

	logPlugin := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
	flusher := loggingplugin.NewLogFlusher(wh.URL, "synthetic-secret", 15*time.Millisecond, 100)
	flusher.SetSpool(store, spoolKey)
	logPlugin.SetFlusher(flusher)

	runCtx, cancelRun := context.WithCancel(context.Background())
	runDone := make(chan struct{})
	go func() {
		defer close(runDone)
		flusher.Run(runCtx)
	}()
	t.Cleanup(func() {
		closeCtx, cancelClose := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancelClose()
		flusher.Close(closeCtx)
		cancelRun()
		<-runDone
	})

	const adminToken = "synthetic-telemetry-drops-spool-admin-token"
	cfg := config.DefaultConfig()
	cfg.Prometheus.Enabled = false
	cfg.Admin.Token = adminToken

	s := &Server{cfg: cfg}
	s.SetTelemetryDropSources(func() int64 { return logPlugin.Dropped() })

	getTelemetryDrops := func() int64 {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
		req.Header.Set("Authorization", "Bearer "+adminToken)
		rec := httptest.NewRecorder()
		s.telemetryDropsHandler(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET /-/telemetry-drops status = %d, want 200", rec.Code)
		}
		var payload map[string]int64
		if err := json.NewDecoder(rec.Body).Decode(&payload); err != nil {
			t.Fatalf("decode /-/telemetry-drops: %v", err)
		}
		return payload["log_flusher_dropped_records"]
	}

	// Flush batch 1 (3 records) -> spooled without eviction.
	for _, id := range []string{"td-1", "td-2", "td-3"} {
		flusher.Enqueue(loggingplugin.TraceRecord{
			RequestID: id,
			Timestamp: now,
			Model:     "gpt-5",
			Metadata:  map[string]string{"cost": "0.25", "key_org_id": "org-a"},
		})
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		if st, err := store.Stats(context.Background()); err == nil && st.Pending == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("timed out waiting for first batch to spool")
		}
		time.Sleep(10 * time.Millisecond)
	}
	if got := getTelemetryDrops(); got != 0 {
		t.Fatalf("log_flusher_dropped_records before eviction = %d, want 0", got)
	}

	// Flush batch 2 (1 record) -> exceeds maxBytes and evicts batch 1 (3 records).
	flusher.Enqueue(loggingplugin.TraceRecord{
		RequestID: "td-4",
		Timestamp: now,
		Model:     "gpt-5",
		Metadata:  map[string]string{"cost": "0.25", "key_org_id": "org-a"},
	})
	deadline = time.Now().Add(5 * time.Second)
	for {
		if logPlugin.Dropped() >= 3 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for spool eviction drop count (got %d)", logPlugin.Dropped())
		}
		time.Sleep(10 * time.Millisecond)
	}

	if got := getTelemetryDrops(); got != 3 {
		t.Fatalf("log_flusher_dropped_records after eviction = %d, want 3", got)
	}
}
