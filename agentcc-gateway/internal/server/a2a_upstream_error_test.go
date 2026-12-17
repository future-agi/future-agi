package server

import (
	"bytes"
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

	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type a2aErrorLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *a2aErrorLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *a2aErrorLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func pollFailedAsyncJob(t *testing.T, gatewayURL, apiKey, jobID string) async.JobResponse {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		req, err := http.NewRequest(http.MethodGet, gatewayURL+"/v1/async/"+jobID, nil)
		if err != nil {
			t.Fatalf("new poll request: %v", err)
		}
		req.Header.Set("Authorization", "Bearer "+apiKey)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET /v1/async/%s: %v", jobID, err)
		}
		raw, readErr := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if readErr != nil {
			t.Fatalf("read poll body: %v", readErr)
		}
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/async/%s status=%d body=%s", jobID, resp.StatusCode, raw)
		}
		var jobResp async.JobResponse
		if err := json.Unmarshal(raw, &jobResp); err != nil {
			t.Fatalf("decode async job %s: %v", raw, err)
		}
		if jobResp.Status == async.StatusFailed || jobResp.Status == async.StatusCompleted {
			return jobResp
		}
		if time.Now().After(deadline) {
			t.Fatalf("async job %s still %q after 5s", jobID, jobResp.Status)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// TestA2AUpstreamFailureReturnsFixedCallerErrorAcrossHTTPRoutes boots a real
// gateway server with A2A agents configured and verifies that failing upstream
// A2A HTTP/JSON-RPC/task responses never leak upstream marker text or secrets
// through streaming, async, or non-streaming /v1/chat/completions routes while
// redacting operator logs.
func TestA2AUpstreamFailureReturnsFixedCallerErrorAcrossHTTPRoutes(t *testing.T) {
	const (
		apiKey       = "synthetic-a2a-err-key"
		httpMarker   = "a2a-http-upstream-marker-5519"
		rpcMarker    = "a2a-rpc-upstream-marker-5520"
		shapedSecret = "sk-proj-MnOpQr1234567890MnOpQr1234567890"
		bearerSecret = "a2a-http-bearer-secret-4411"
	)

	var cardWG sync.WaitGroup
	cardWG.Add(2)

	var httpCardOnce sync.Once
	httpFailAgent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/.well-known/agent.json") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"name":"remote-http"}`)
			httpCardOnce.Do(cardWG.Done)
			return
		}
		w.WriteHeader(http.StatusInternalServerError)
		fmt.Fprintf(w, "upstream crash %s key=%s Authorization: Bearer %s", httpMarker, shapedSecret, bearerSecret)
	}))
	t.Cleanup(httpFailAgent.Close)

	var rpcCardOnce sync.Once
	rpcFailAgent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/.well-known/agent.json") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"name":"remote-rpc"}`)
			rpcCardOnce.Do(cardWG.Done)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"upstream rpc %s key=%s Authorization: Bearer %s"}}`, rpcMarker, shapedSecret, bearerSecret)
	}))
	t.Cleanup(rpcFailAgent.Close)

	logs := &a2aErrorLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "a2a-err-key",
			Key:     apiKey,
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id": "org-a2a-err",
			},
		},
	}
	cfg.A2A = config.A2AConfig{
		Enabled: true,
		Card:    config.A2ACardConfig{Name: "gw-test"},
		Agents: map[string]config.A2AAgentConfig{
			"remote-http": {URL: httpFailAgent.URL},
			"remote-rpc":  {URL: rpcFailAgent.URL},
		},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(keys, true))

	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })

	// Wait for background agent-card fetches so agents stay healthy and cannot
	// race with server cleanup.
	cardsDone := make(chan struct{})
	go func() {
		cardWG.Wait()
		close(cardsDone)
	}()
	select {
	case <-cardsDone:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for A2A agent card fetches")
	}

	gateway := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gateway.Close)

	for _, tc := range []struct {
		model  string
		marker string
	}{
		{model: "a2a/remote-http", marker: httpMarker},
		{model: "a2a/remote-rpc", marker: rpcMarker},
	} {
		// 1. Streaming POST /v1/chat/completions (pre-first-chunk A2A error exits
		// via WriteErrorFromError as HTTP 500 without leaking upstream detail).
		streamPayload := fmt.Sprintf(`{"model":%q,"stream":true,"messages":[{"role":"user","content":"hi"}]}`, tc.model)
		streamReq, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions", strings.NewReader(streamPayload))
		if err != nil {
			t.Fatalf("new stream request: %v", err)
		}
		streamReq.Header.Set("Content-Type", "application/json")
		streamReq.Header.Set("Authorization", "Bearer "+apiKey)
		streamResp, err := http.DefaultClient.Do(streamReq)
		if err != nil {
			t.Fatalf("stream POST %s: %v", tc.model, err)
		}
		streamBytes, _ := io.ReadAll(streamResp.Body)
		_ = streamResp.Body.Close()
		streamBody := string(streamBytes)
		if streamResp.StatusCode != http.StatusInternalServerError {
			t.Fatalf("stream %s status=%d body=%s, want 500", tc.model, streamResp.StatusCode, streamBody)
		}
		if !strings.Contains(streamBody, "internal server error") {
			t.Errorf("stream %s body = %q, want generic internal server error", tc.model, streamBody)
		}
		if strings.Contains(streamBody, tc.marker) || strings.Contains(streamBody, shapedSecret) || strings.Contains(streamBody, bearerSecret) {
			t.Errorf("stream %s leaked upstream marker or secret: %q", tc.model, streamBody)
		}

		// 2. Async POST /v1/chat/completions -> GET /v1/async/{job_id}.
		asyncPayload := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hi"}]}`, tc.model)
		asyncReq, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions", strings.NewReader(asyncPayload))
		if err != nil {
			t.Fatalf("new async request: %v", err)
		}
		asyncReq.Header.Set("Content-Type", "application/json")
		asyncReq.Header.Set("Authorization", "Bearer "+apiKey)
		asyncReq.Header.Set("x-agentcc-async", "true")
		asyncResp, err := http.DefaultClient.Do(asyncReq)
		if err != nil {
			t.Fatalf("async POST %s: %v", tc.model, err)
		}
		submitBytes, _ := io.ReadAll(asyncResp.Body)
		_ = asyncResp.Body.Close()
		if asyncResp.StatusCode != http.StatusAccepted {
			t.Fatalf("async submit %s status=%d body=%s", tc.model, asyncResp.StatusCode, submitBytes)
		}
		var submitted struct {
			JobID string `json:"job_id"`
		}
		if err := json.Unmarshal(submitBytes, &submitted); err != nil || submitted.JobID == "" {
			t.Fatalf("decode async submit %s: %v", submitBytes, err)
		}
		failedJob := pollFailedAsyncJob(t, gateway.URL, apiKey, submitted.JobID)
		if failedJob.Status != async.StatusFailed || failedJob.Error == nil {
			t.Fatalf("async job %s = %+v, want failed with error", submitted.JobID, failedJob)
		}
		if !strings.Contains(failedJob.Error.Message, "upstream server error") {
			t.Errorf("async %s error = %q, want fixed upstream server error", tc.model, failedJob.Error.Message)
		}
		if strings.Contains(failedJob.Error.Message, tc.marker) || strings.Contains(failedJob.Error.Message, shapedSecret) || strings.Contains(failedJob.Error.Message, bearerSecret) {
			t.Errorf("async %s leaked upstream marker or secret: %q", tc.model, failedJob.Error.Message)
		}

		// 3. Non-streaming POST /v1/chat/completions.
		syncReq, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions", strings.NewReader(asyncPayload))
		if err != nil {
			t.Fatalf("new sync request: %v", err)
		}
		syncReq.Header.Set("Content-Type", "application/json")
		syncReq.Header.Set("Authorization", "Bearer "+apiKey)
		syncResp, err := http.DefaultClient.Do(syncReq)
		if err != nil {
			t.Fatalf("sync POST %s: %v", tc.model, err)
		}
		syncBytes, _ := io.ReadAll(syncResp.Body)
		_ = syncResp.Body.Close()
		if syncResp.StatusCode != http.StatusInternalServerError {
			t.Fatalf("sync %s status=%d body=%s, want 500", tc.model, syncResp.StatusCode, syncBytes)
		}
		if strings.Contains(string(syncBytes), tc.marker) || strings.Contains(string(syncBytes), shapedSecret) || strings.Contains(string(syncBytes), bearerSecret) {
			t.Errorf("sync %s leaked upstream marker or secret: %s", tc.model, syncBytes)
		}
	}

	logOut := logs.String()
	for _, want := range []string{
		"a2a provider request failed",
		"error_class=http_status",
		"status=500",
		"error_class=rpc_error",
		"rpc_code=-32603",
		"REDACTED",
	} {
		if !strings.Contains(logOut, want) {
			t.Errorf("operator logs missing %q:\n%s", want, logOut)
		}
	}
	if strings.Contains(logOut, httpMarker) {
		t.Errorf("operator logs dumped whole HTTP error body:\n%s", logOut)
	}
	if strings.Contains(logOut, shapedSecret) || strings.Contains(logOut, bearerSecret) {
		t.Errorf("operator logs leaked secret:\n%s", logOut)
	}
}
