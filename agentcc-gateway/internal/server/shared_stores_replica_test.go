package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	agentcca2a "github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/tenancy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	replicaOwnerToken   = "replica-owner-token"
	replicaForeignToken = "replica-foreign-token"
	replicaAdminToken   = "replica-admin-token"
)

func newSharedStoreReplica(t *testing.T, upstreamURL string, client *redisstate.Client, prefix string, configure ...func(*config.Config)) (*Server, func() error) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Redis.Prefix = prefix
	cfg.Admin.Token = replicaAdminToken
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Key: replicaOwnerToken, KeyType: "internal", Metadata: map[string]string{"org_id": "alpha"}},
		{Key: replicaForeignToken, KeyType: "internal", Metadata: map[string]string{"org_id": "beta"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		APIFormat: "openai",
		APIKey:    "fixture-operator-provider",
		BaseURL:   upstreamURL,
		Models:    []string{"gpt-4o"},
	}
	cfg.MCP.Enabled = true
	cfg.MCP.Endpoint = "/mcp"
	cfg.MCP.SessionTTL = 5 * time.Minute
	cfg.A2A.Enabled = true
	cfg.A2A.Card = config.A2ACardConfig{
		Name:        "replica-gateway",
		Description: "Multi-replica test gateway",
		Version:     "1.0",
	}
	for _, change := range configure {
		change(cfg)
	}

	keys := auth.NewKeyStore(cfg.Auth)
	orgs := tenant.NewStore()
	orgs.Set("alpha", &tenant.OrgConfig{})
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	engine := pipeline.NewEngine(authplugin.New(keys, cfg.Auth.Enabled))
	var srv *Server
	if client != nil {
		srv = New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), orgs, nil, client)
	} else {
		srv = New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	}
	srv.ready.Store(true)
	if m := srv.MCP(); m != nil {
		mgr := tenancy.New(tenancy.Options{Store: srv.TenantStore, MCP: cfg.MCP, Deps: m.Deps, Adopt: m.StaticClients, Publish: m.SetStaticClient})
		m.SetTenancy(mgr)
		t.Cleanup(func() { _ = mgr.Close(context.Background()) })
	}

	var stopOnce sync.Once
	var stopErr error
	shutdown := func() error {
		stopOnce.Do(func() {
			stopErr = srv.Shutdown(context.Background())
		})
		return stopErr
	}
	t.Cleanup(func() { _ = shutdown() })
	return srv, shutdown
}

func doReplicaHTTP(srv *Server, method, path, token string, body io.Reader, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, path, body)
	req.RemoteAddr = "198.51.100.10:42000"
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func multipartFileBody(t *testing.T, filename, purpose string, content []byte) (*bytes.Buffer, string) {
	t.Helper()
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	if err := mw.WriteField("purpose", purpose); err != nil {
		t.Fatal(err)
	}
	fw, err := mw.CreateFormFile("file", filename)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := fw.Write(content); err != nil {
		t.Fatal(err)
	}
	if err := mw.Close(); err != nil {
		t.Fatal(err)
	}
	return &buf, mw.FormDataContentType()
}

func a2aJSONRPCBody(t *testing.T, method string, params any) []byte {
	t.Helper()
	rawParams, err := json.Marshal(params)
	if err != nil {
		t.Fatal(err)
	}
	body, err := json.Marshal(mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  method,
		Params:  rawParams,
	})
	if err != nil {
		t.Fatal(err)
	}
	return body
}

// TestSharedStoresHTTP_UnavailableReturns503AndNotFoundUsesFixedText runs
// without Redis and verifies that every store's HTTP routes return fixed-text
// not-found errors (never echoing caller IDs) and 503 when Redis is unavailable.
func TestSharedStoresHTTP_UnavailableReturns503AndNotFoundUsesFixedText(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-1","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
	}))
	defer upstream.Close()

	// 1. Fixed-text not-found across all five stores (in-memory mode).
	srv, _ := newSharedStoreReplica(t, upstream.URL, nil, "test:mem:")
	const probeID = "probe-missing-id-xyz"

	checkNoEcho := func(name string, w *httptest.ResponseRecorder, wantCode int, wantSubstr string) {
		t.Helper()
		if w.Code != wantCode {
			t.Errorf("%s: status = %d, want %d; body=%s", name, w.Code, wantCode, w.Body.String())
		}
		if wantSubstr != "" && !strings.Contains(w.Body.String(), wantSubstr) {
			t.Errorf("%s: body = %q, want substring %q", name, w.Body.String(), wantSubstr)
		}
		if strings.Contains(w.Body.String(), probeID) {
			t.Errorf("%s: not-found body echoed caller ID %q: %s", name, probeID, w.Body.String())
		}
	}

	checkNoEcho("async get missing", doReplicaHTTP(srv, http.MethodGet, "/v1/async/"+probeID, replicaOwnerToken, nil, nil), http.StatusNotFound, "Async job not found")
	checkNoEcho("async delete missing", doReplicaHTTP(srv, http.MethodDelete, "/v1/async/"+probeID, replicaOwnerToken, nil, nil), http.StatusNotFound, "Async job not found")
	checkNoEcho("file get missing", doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+probeID, replicaOwnerToken, nil, nil), http.StatusNotFound, "File not found")
	checkNoEcho("file content missing", doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+probeID+"/content", replicaOwnerToken, nil, nil), http.StatusNotFound, "File not found")
	checkNoEcho("file delete missing", doReplicaHTTP(srv, http.MethodDelete, "/v1/files/"+probeID, replicaOwnerToken, nil, nil), http.StatusNotFound, "File not found")
	checkNoEcho("response get missing", doReplicaHTTP(srv, http.MethodGet, "/v1/responses/"+probeID, replicaOwnerToken, nil, nil), http.StatusNotFound, "Response not found")
	checkNoEcho("response delete missing", doReplicaHTTP(srv, http.MethodDelete, "/v1/responses/"+probeID, replicaOwnerToken, nil, nil), http.StatusNotFound, "Response not found")
	checkNoEcho("a2a get missing", doReplicaHTTP(srv, http.MethodPost, "/v1/a2a", replicaOwnerToken, bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodTasksGet, agentcca2a.TaskGetParams{TaskID: probeID})), map[string]string{"Content-Type": "application/json"}), http.StatusOK, `"task not found"`)
	checkNoEcho("a2a cancel missing", doReplicaHTTP(srv, http.MethodPost, "/v1/a2a", replicaOwnerToken, bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodTasksCancel, agentcca2a.TaskCancelParams{TaskID: probeID})), map[string]string{"Content-Type": "application/json"}), http.StatusOK, `"task not found"`)
	checkNoEcho("mcp post missing session", doReplicaHTTP(srv, http.MethodPost, "/mcp", replicaOwnerToken, bytes.NewReader(a2aJSONRPCBody(t, mcp.MethodToolsList, struct{}{})), map[string]string{"Content-Type": "application/json", "MCP-Session-Id": probeID}), http.StatusNotFound, "")
	checkNoEcho("mcp sse missing session", doReplicaHTTP(srv, http.MethodGet, "/mcp", replicaOwnerToken, nil, map[string]string{"MCP-Session-Id": probeID}), http.StatusNotFound, "invalid or expired session")

	// 2. Store unavailable returns 503 (never 404) for async, files, and responses HTTP routes.
	unavailSrv, _ := newSharedStoreReplica(t, upstream.URL, nil, "test:unavail:")
	unavailAsync := async.NewRedisStore(nil, "test:unavail:async:")
	unavailSrv.handlers.asyncStore = unavailAsync
	unavailSrv.handlers.asyncWorker = async.NewWorker(unavailAsync, async.WorkerConfig{MaxWorkers: 1})
	unavailSrv.handlers.fileStore = files.NewRedisStore(nil, "test:unavail:files:")
	unavailSrv.handlers.responsesStore = responses.NewRedisStore(nil, "test:unavail:responses:", time.Hour)

	uploadBody, uploadCT := multipartFileBody(t, "test.txt", "batch", []byte("abc"))
	for _, tc := range []struct {
		name    string
		method  string
		path    string
		body    io.Reader
		headers map[string]string
	}{
		{"async submit", http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`), map[string]string{"Content-Type": "application/json", "x-agentcc-async": "true"}},
		{"async get", http.MethodGet, "/v1/async/async-1", nil, nil},
		{"async delete", http.MethodDelete, "/v1/async/async-1", nil, nil},
		{"file upload", http.MethodPost, "/v1/files", uploadBody, map[string]string{"Content-Type": uploadCT}},
		{"file list", http.MethodGet, "/v1/files", nil, nil},
		{"file get", http.MethodGet, "/v1/files/file-1", nil, nil},
		{"file content", http.MethodGet, "/v1/files/file-1/content", nil, nil},
		{"file delete", http.MethodDelete, "/v1/files/file-1", nil, nil},
		{"response get", http.MethodGet, "/v1/responses/resp-1", nil, nil},
		{"response delete", http.MethodDelete, "/v1/responses/resp-1", nil, nil},
	} {
		w := doReplicaHTTP(unavailSrv, tc.method, tc.path, replicaOwnerToken, tc.body, tc.headers)
		if w.Code != http.StatusServiceUnavailable {
			t.Errorf("%s: status = %d, want 503; body=%s", tc.name, w.Code, w.Body.String())
		}
		if !strings.Contains(w.Body.String(), "store_unavailable") {
			t.Errorf("%s: body = %q, want code store_unavailable", tc.name, w.Body.String())
		}
	}
}

// TestSharedStores_CrossReplicaAndRestartHTTP exercises all five gateway stores
// (async jobs, files, Responses store, A2A tasks, MCP sessions) end-to-end
// through real HTTP routes across replica A, replica B, and a restarted replica C.
func TestSharedStores_CrossReplicaAndRestartHTTP(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	var chatCalls atomic.Int32
	var slowMode atomic.Bool
	slowStarted := make(chan struct{}, 4)
	slowCanceled := make(chan struct{}, 4)

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/responses":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"resp_replica_1","object":"response","status":"completed","model":"gpt-4o","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hello from responses"}]}],"usage":{"input_tokens":3,"output_tokens":4,"total_tokens":7}}`))
		case "/v1/chat/completions":
			chatCalls.Add(1)
			// Net/http watches for a closed client connection only after the
			// request body is read, so drain it for r.Context() to observe the
			// gateway canceling its upstream call.
			_, _ = io.Copy(io.Discard, r.Body)
			if slowMode.Load() {
				select {
				case slowStarted <- struct{}{}:
				default:
				}
				select {
				case <-r.Context().Done():
					select {
					case slowCanceled <- struct{}{}:
					default:
					}
					return
				case <-time.After(5 * time.Second):
				}
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"chatcmpl-replica","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"replica answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer upstream.Close()

	client, prefix := batchtest.RedisNamespace(t, addr)
	replicaA, shutdownA := newSharedStoreReplica(t, upstream.URL, client, prefix)
	replicaB, _ := newSharedStoreReplica(t, upstream.URL, client, prefix)

	// Allow Redis pub/sub subscribers on A and B to attach.
	time.Sleep(40 * time.Millisecond)

	// --- 1. Files API: upload on A -> list/get/content on B -> restart A -> download & delete on C ---
	fileBytes := []byte("{\"custom_id\":\"row-1\",\"body\":\"hello\"}\n")
	uploadBuf, uploadCT := multipartFileBody(t, "batch.jsonl", "batch", fileBytes)
	wUpload := doReplicaHTTP(replicaA, http.MethodPost, "/v1/files", replicaOwnerToken, uploadBuf, map[string]string{"Content-Type": uploadCT})
	if wUpload.Code != http.StatusOK {
		t.Fatalf("upload on A: %d %s", wUpload.Code, wUpload.Body.String())
	}
	var uploaded models.FileObject
	if err := json.Unmarshal(wUpload.Body.Bytes(), &uploaded); err != nil || uploaded.ID == "" {
		t.Fatalf("upload decode: %v body=%s", err, wUpload.Body.String())
	}

	wListB := doReplicaHTTP(replicaB, http.MethodGet, "/v1/files?purpose=batch", replicaOwnerToken, nil, nil)
	if wListB.Code != http.StatusOK || !strings.Contains(wListB.Body.String(), uploaded.ID) {
		t.Fatalf("list on B: %d %s", wListB.Code, wListB.Body.String())
	}
	wGetB := doReplicaHTTP(replicaB, http.MethodGet, "/v1/files/"+uploaded.ID, replicaOwnerToken, nil, nil)
	if wGetB.Code != http.StatusOK {
		t.Fatalf("get file on B: %d %s", wGetB.Code, wGetB.Body.String())
	}
	wContentB := doReplicaHTTP(replicaB, http.MethodGet, "/v1/files/"+uploaded.ID+"/content", replicaOwnerToken, nil, nil)
	if wContentB.Code != http.StatusOK || !bytes.Equal(wContentB.Body.Bytes(), fileBytes) {
		t.Fatalf("get file content on B: %d %q", wContentB.Code, wContentB.Body.String())
	}
	// Foreign org gets fixed-text 404.
	wForeignFile := doReplicaHTTP(replicaB, http.MethodGet, "/v1/files/"+uploaded.ID, replicaForeignToken, nil, nil)
	if wForeignFile.Code != http.StatusNotFound || !strings.Contains(wForeignFile.Body.String(), "File not found") {
		t.Fatalf("foreign file get: %d %s", wForeignFile.Code, wForeignFile.Body.String())
	}

	// --- 2. Responses store: create on A -> read on B -> foreign 404 -> survives restart ---
	wCreateResp := doReplicaHTTP(replicaA, http.MethodPost, "/v1/responses", replicaOwnerToken, strings.NewReader(`{"model":"gpt-4o","input":"hello"}`), map[string]string{"Content-Type": "application/json"})
	if wCreateResp.Code != http.StatusOK {
		t.Fatalf("POST /v1/responses on A: %d %s", wCreateResp.Code, wCreateResp.Body.String())
	}
	wGetRespB := doReplicaHTTP(replicaB, http.MethodGet, "/v1/responses/resp_replica_1", replicaOwnerToken, nil, nil)
	if wGetRespB.Code != http.StatusOK || !strings.Contains(wGetRespB.Body.String(), "hello from responses") {
		t.Fatalf("GET /v1/responses on B: %d %s", wGetRespB.Code, wGetRespB.Body.String())
	}
	wForeignResp := doReplicaHTTP(replicaB, http.MethodGet, "/v1/responses/resp_replica_1", replicaForeignToken, nil, nil)
	if wForeignResp.Code != http.StatusNotFound || !strings.Contains(wForeignResp.Body.String(), "Response not found") {
		t.Fatalf("foreign GET /v1/responses: %d %s", wForeignResp.Code, wForeignResp.Body.String())
	}

	// --- 3. Async jobs: submit on A -> read completed on B -> cross-replica cancel in-flight -> queued takeover ---
	wAsyncSub := doReplicaHTTP(replicaA, http.MethodPost, "/v1/chat/completions", replicaOwnerToken,
		strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"async hello"}]}`),
		map[string]string{"Content-Type": "application/json", "x-agentcc-async": "true"},
	)
	if wAsyncSub.Code != http.StatusAccepted {
		t.Fatalf("async submit on A: %d %s", wAsyncSub.Code, wAsyncSub.Body.String())
	}
	var asyncSubmitted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(wAsyncSub.Body.Bytes(), &asyncSubmitted); err != nil || asyncSubmitted.JobID == "" {
		t.Fatalf("async submit decode: %v body=%s", err, wAsyncSub.Body.String())
	}
	deadline := time.Now().Add(5 * time.Second)
	var asyncCompleted bool
	for time.Now().Before(deadline) {
		wPoll := doReplicaHTTP(replicaB, http.MethodGet, "/v1/async/"+asyncSubmitted.JobID, replicaOwnerToken, nil, nil)
		if wPoll.Code == http.StatusOK && strings.Contains(wPoll.Body.String(), `"status":"completed"`) && strings.Contains(wPoll.Body.String(), "replica answer") {
			asyncCompleted = true
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if !asyncCompleted {
		t.Fatalf("async job %s did not complete visibly on replica B", asyncSubmitted.JobID)
	}
	wForeignAsync := doReplicaHTTP(replicaB, http.MethodGet, "/v1/async/"+asyncSubmitted.JobID, replicaForeignToken, nil, nil)
	if wForeignAsync.Code != http.StatusNotFound || !strings.Contains(wForeignAsync.Body.String(), "Async job not found") {
		t.Fatalf("foreign async get: %d %s", wForeignAsync.Code, wForeignAsync.Body.String())
	}

	// Cross-replica cancel of an in-flight async job (submit on A, cancel on B -> A upstream ctx canceled).
	slowMode.Store(true)
	wSlowAsync := doReplicaHTTP(replicaA, http.MethodPost, "/v1/chat/completions", replicaOwnerToken,
		strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"slow async"}]}`),
		map[string]string{"Content-Type": "application/json", "x-agentcc-async": "true"},
	)
	if wSlowAsync.Code != http.StatusAccepted {
		t.Fatalf("slow async submit on A: %d %s", wSlowAsync.Code, wSlowAsync.Body.String())
	}
	var slowAsyncSub struct {
		JobID string `json:"job_id"`
	}
	_ = json.Unmarshal(wSlowAsync.Body.Bytes(), &slowAsyncSub)
	select {
	case <-slowStarted:
	case <-time.After(3 * time.Second):
		t.Fatal("slow async job did not reach upstream")
	}
	wDelAsyncB := doReplicaHTTP(replicaB, http.MethodDelete, "/v1/async/"+slowAsyncSub.JobID, replicaOwnerToken, nil, nil)
	if wDelAsyncB.Code != http.StatusOK {
		t.Fatalf("DELETE /v1/async on B: %d %s", wDelAsyncB.Code, wDelAsyncB.Body.String())
	}
	select {
	case <-slowCanceled:
	case <-time.After(3 * time.Second):
		t.Fatal("in-flight async job on replica A was not canceled after DELETE on replica B")
	}
	if wAfterDel := doReplicaHTTP(replicaA, http.MethodGet, "/v1/async/"+slowAsyncSub.JobID, replicaOwnerToken, nil, nil); wAfterDel.Code != http.StatusNotFound {
		t.Fatalf("GET canceled async job on A: %d %s, want 404", wAfterDel.Code, wAfterDel.Body.String())
	}

	// --- 4. A2A tasks: sync send on A -> read on B; returnImmediately on A -> cancel on B ---
	slowMode.Store(false)
	wA2ASync := doReplicaHTTP(replicaA, http.MethodPost, "/v1/a2a", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodMessageSend, a2aSendParams(false))),
		map[string]string{"Content-Type": "application/json"},
	)
	if wA2ASync.Code != http.StatusOK {
		t.Fatalf("A2A sync send on A: %d %s", wA2ASync.Code, wA2ASync.Body.String())
	}
	var a2aSyncMsg mcp.Message
	if err := json.Unmarshal(wA2ASync.Body.Bytes(), &a2aSyncMsg); err != nil || a2aSyncMsg.Error != nil {
		t.Fatalf("A2A sync decode: err=%v rpcErr=%v body=%s", err, a2aSyncMsg.Error, wA2ASync.Body.String())
	}
	var a2aSyncTask agentcca2a.Task
	_ = json.Unmarshal(a2aSyncMsg.Result, &a2aSyncTask)
	if a2aSyncTask.ID == "" || a2aSyncTask.Status.State != agentcca2a.TaskStatusCompleted {
		t.Fatalf("A2A sync task = %+v, want completed", a2aSyncTask)
	}
	wA2AGetB := doReplicaHTTP(replicaB, http.MethodPost, "/v1/a2a", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodTasksGet, agentcca2a.TaskGetParams{TaskID: a2aSyncTask.ID})),
		map[string]string{"Content-Type": "application/json"},
	)
	if wA2AGetB.Code != http.StatusOK || !strings.Contains(wA2AGetB.Body.String(), "replica answer") {
		t.Fatalf("A2A tasks/get on B: %d %s", wA2AGetB.Code, wA2AGetB.Body.String())
	}

	// returnImmediately A2A task on A cancelled on B.
	slowMode.Store(true)
	wA2AAsync := doReplicaHTTP(replicaA, http.MethodPost, "/v1/a2a", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodMessageSend, a2aSendParams(true))),
		map[string]string{"Content-Type": "application/json"},
	)
	var a2aAsyncMsg mcp.Message
	_ = json.Unmarshal(wA2AAsync.Body.Bytes(), &a2aAsyncMsg)
	var a2aAsyncTask agentcca2a.Task
	_ = json.Unmarshal(a2aAsyncMsg.Result, &a2aAsyncTask)
	if a2aAsyncTask.Status.State != agentcca2a.TaskStatusWorking {
		t.Fatalf("A2A async task = %+v, want working", a2aAsyncTask)
	}
	select {
	case <-slowStarted:
	case <-time.After(3 * time.Second):
		t.Fatal("slow A2A task did not reach upstream")
	}
	wA2ACancelB := doReplicaHTTP(replicaB, http.MethodPost, "/v1/a2a", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodTasksCancel, agentcca2a.TaskCancelParams{TaskID: a2aAsyncTask.ID})),
		map[string]string{"Content-Type": "application/json"},
	)
	if wA2ACancelB.Code != http.StatusOK || !strings.Contains(wA2ACancelB.Body.String(), `"canceled"`) {
		t.Fatalf("A2A tasks/cancel on B: %d %s", wA2ACancelB.Code, wA2ACancelB.Body.String())
	}
	select {
	case <-slowCanceled:
	case <-time.After(3 * time.Second):
		t.Fatal("in-flight A2A task on replica A was not canceled after tasks/cancel on B")
	}
	slowMode.Store(false)

	// --- 5. MCP sessions: initialize on A -> tools/list & status on B -> survives restart ---
	initParams := mcp.InitializeParams{
		ProtocolVersion: mcp.ProtocolVersion,
		ClientInfo:      mcp.Implementation{Name: "replica-user", Version: "1.0"},
	}
	wMCPInit := doReplicaHTTP(replicaA, http.MethodPost, "/mcp", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, mcp.MethodInitialize, initParams)),
		map[string]string{"Content-Type": "application/json"},
	)
	if wMCPInit.Code != http.StatusOK {
		t.Fatalf("MCP initialize on A: %d %s", wMCPInit.Code, wMCPInit.Body.String())
	}
	sessionID := wMCPInit.Header().Get("MCP-Session-Id")
	if sessionID == "" {
		t.Fatal("MCP initialize returned empty MCP-Session-Id")
	}
	wMCPListB := doReplicaHTTP(replicaB, http.MethodPost, "/mcp", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, mcp.MethodToolsList, struct{}{})),
		map[string]string{"Content-Type": "application/json", "MCP-Session-Id": sessionID},
	)
	if wMCPListB.Code != http.StatusOK {
		t.Fatalf("MCP tools/list on B: %d %s", wMCPListB.Code, wMCPListB.Body.String())
	}
	wMCPStatusB := doReplicaHTTP(replicaB, http.MethodGet, "/-/mcp/status?org_id=alpha", replicaAdminToken, nil, nil)
	if wMCPStatusB.Code != http.StatusOK || replicaB.mcp.SessionCount() != 1 {
		t.Fatalf("MCP status on B: %d %s (sessions=%d)", wMCPStatusB.Code, wMCPStatusB.Body.String(), replicaB.mcp.SessionCount())
	}

	// --- 6. Queued async takeover after replica A's worker stops (non-bearer auth re-binding on B) ---
	replicaA.asyncWorker.Stop()
	callsBeforeTakeover := chatCalls.Load()
	wTakeoverSub := doReplicaHTTP(replicaA, http.MethodPost, "/v1/chat/completions", replicaOwnerToken,
		strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"takeover job"}]}`),
		map[string]string{"Content-Type": "application/json", "x-agentcc-async": "true"},
	)
	if wTakeoverSub.Code != http.StatusAccepted {
		t.Fatalf("takeover async submit on A: %d %s", wTakeoverSub.Code, wTakeoverSub.Body.String())
	}
	var takeoverSub struct {
		JobID string `json:"job_id"`
	}
	_ = json.Unmarshal(wTakeoverSub.Body.Bytes(), &takeoverSub)

	// Confirm raw API key was never persisted in Redis for this job.
	rawFields, err := client.Redis().HGetAll(context.Background(), prefix+"async:v1:{"+takeoverSub.JobID+"}:job").Result()
	if err != nil {
		t.Fatalf("HGetAll takeover job: %v", err)
	}
	if strings.Contains(rawFields["payload"], replicaOwnerToken) {
		t.Fatal("raw API key token persisted in Redis async job payload")
	}

	// --- 7. Restart replica A completely -> fresh replica C reads all five stores ---
	if err := shutdownA(); err != nil {
		t.Fatalf("shutdown replica A: %v", err)
	}
	replicaC, _ := newSharedStoreReplica(t, upstream.URL, client, prefix)

	// Takeover async job completes exactly once via replica B/C and is readable on C.
	takeoverDone := false
	deadline = time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		wPollC := doReplicaHTTP(replicaC, http.MethodGet, "/v1/async/"+takeoverSub.JobID, replicaOwnerToken, nil, nil)
		if wPollC.Code == http.StatusOK && strings.Contains(wPollC.Body.String(), `"status":"completed"`) {
			takeoverDone = true
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if !takeoverDone {
		t.Fatalf("queued async job %s did not complete after replica A restart", takeoverSub.JobID)
	}
	if gotCalls := chatCalls.Load() - callsBeforeTakeover; gotCalls != 1 {
		t.Fatalf("takeover job upstream calls = %d, want 1", gotCalls)
	}

	// Original completed async job survives replica A restart.
	if wC := doReplicaHTTP(replicaC, http.MethodGet, "/v1/async/"+asyncSubmitted.JobID, replicaOwnerToken, nil, nil); wC.Code != http.StatusOK || !strings.Contains(wC.Body.String(), "replica answer") {
		t.Fatalf("async job on C after restart: %d %s", wC.Code, wC.Body.String())
	}

	// File survives replica A restart, and DELETE on C removes it from B.
	if wFileC := doReplicaHTTP(replicaC, http.MethodGet, "/v1/files/"+uploaded.ID+"/content", replicaOwnerToken, nil, nil); wFileC.Code != http.StatusOK || !bytes.Equal(wFileC.Body.Bytes(), fileBytes) {
		t.Fatalf("file content on C after restart: %d %q", wFileC.Code, wFileC.Body.String())
	}
	if wDelFileC := doReplicaHTTP(replicaC, http.MethodDelete, "/v1/files/"+uploaded.ID, replicaOwnerToken, nil, nil); wDelFileC.Code != http.StatusOK {
		t.Fatalf("file delete on C: %d %s", wDelFileC.Code, wDelFileC.Body.String())
	}
	if wFileAfter := doReplicaHTTP(replicaB, http.MethodGet, "/v1/files/"+uploaded.ID, replicaOwnerToken, nil, nil); wFileAfter.Code != http.StatusNotFound {
		t.Fatalf("file on B after delete on C: %d %s, want 404", wFileAfter.Code, wFileAfter.Body.String())
	}

	// Stored response survives replica A restart, and DELETE on C removes it from B.
	if wRespC := doReplicaHTTP(replicaC, http.MethodGet, "/v1/responses/resp_replica_1", replicaOwnerToken, nil, nil); wRespC.Code != http.StatusOK || !strings.Contains(wRespC.Body.String(), "hello from responses") {
		t.Fatalf("response on C after restart: %d %s", wRespC.Code, wRespC.Body.String())
	}
	if wDelRespC := doReplicaHTTP(replicaC, http.MethodDelete, "/v1/responses/resp_replica_1", replicaOwnerToken, nil, nil); wDelRespC.Code != http.StatusOK {
		t.Fatalf("response delete on C: %d %s", wDelRespC.Code, wDelRespC.Body.String())
	}
	if wRespAfter := doReplicaHTTP(replicaB, http.MethodGet, "/v1/responses/resp_replica_1", replicaOwnerToken, nil, nil); wRespAfter.Code != http.StatusNotFound {
		t.Fatalf("response on B after delete on C: %d %s, want 404", wRespAfter.Code, wRespAfter.Body.String())
	}

	// A2A tasks (both completed and canceled) survive replica A restart.
	if wA2AC := doReplicaHTTP(replicaC, http.MethodPost, "/v1/a2a", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodTasksGet, agentcca2a.TaskGetParams{TaskID: a2aSyncTask.ID})),
		map[string]string{"Content-Type": "application/json"},
	); wA2AC.Code != http.StatusOK || !strings.Contains(wA2AC.Body.String(), "replica answer") {
		t.Fatalf("A2A completed task on C after restart: %d %s", wA2AC.Code, wA2AC.Body.String())
	}
	if wA2ACanceledC := doReplicaHTTP(replicaC, http.MethodPost, "/v1/a2a", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, agentcca2a.MethodTasksGet, agentcca2a.TaskGetParams{TaskID: a2aAsyncTask.ID})),
		map[string]string{"Content-Type": "application/json"},
	); wA2ACanceledC.Code != http.StatusOK || !strings.Contains(wA2ACanceledC.Body.String(), `"canceled"`) {
		t.Fatalf("A2A canceled task on C after restart: %d %s", wA2ACanceledC.Code, wA2ACanceledC.Body.String())
	}

	// MCP session survives replica A restart (both JSON-RPC POST and SSE GET).
	if wMCPC := doReplicaHTTP(replicaC, http.MethodPost, "/mcp", replicaOwnerToken,
		bytes.NewReader(a2aJSONRPCBody(t, mcp.MethodToolsList, struct{}{})),
		map[string]string{"Content-Type": "application/json", "MCP-Session-Id": sessionID},
	); wMCPC.Code != http.StatusOK {
		t.Fatalf("MCP tools/list on C after restart: %d %s", wMCPC.Code, wMCPC.Body.String())
	}
	sseCtx, sseCancel := context.WithCancel(context.Background())
	sseCancel()
	sseReq := httptest.NewRequest(http.MethodGet, "/mcp", nil).WithContext(sseCtx)
	sseReq.RemoteAddr = "198.51.100.10:42000"
	sseReq.Header.Set("Authorization", "Bearer "+replicaOwnerToken)
	sseReq.Header.Set("MCP-Session-Id", sessionID)
	wSSEC := httptest.NewRecorder()
	replicaC.httpServer.Handler.ServeHTTP(wSSEC, sseReq)
	if wSSEC.Code != http.StatusOK {
		t.Fatalf("MCP SSE on C after restart: %d %s", wSSEC.Code, wSSEC.Body.String())
	}
}

func TestSharedStores_BootDuringRedisOutageFailsClosedAndStaysReadyWithRedisDegraded(t *testing.T) {
	resilient, connected, err := redisstate.NewResilientClient(redisstate.Config{
		Address: "127.0.0.1:1",
		Timeout: 100 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewResilientClient: %v", err)
	}
	defer resilient.Close()
	if connected {
		t.Fatal("expected connected=false against closed port")
	}

	srv, _ := newSharedStoreReplica(t, "http://127.0.0.1:1", resilient, "agentcc:outage-test:")

	// Right after boot /readyz answers 503 while the delegated nonce epoch warms
	// up, Redis or not; that 503 still wins over the Redis report.
	if w := doReplicaHTTP(srv, http.MethodGet, "/readyz", "", nil, nil); w.Code != http.StatusServiceUnavailable || !strings.Contains(w.Body.String(), "delegated nonce epoch warming") {
		t.Fatalf("/readyz while warming during a Redis outage = %d %s, want 503 delegated nonce epoch warming", w.Code, w.Body.String())
	}
	srv.delegated = auth.NewEnvelopeVerifier(srv.cfg.Admin.Token, time.Now().Add(-time.Minute))

	// /readyz is the readiness probe for every replica, and they all share this
	// Redis: an outage must not take the pods out of service. Once warm it
	// stays 200 and reports Redis as degraded while the circuit breaker is open.
	wReady := doReplicaHTTP(srv, http.MethodGet, "/readyz", "", nil, nil)
	var ready struct {
		Status string `json:"status"`
		Redis  string `json:"redis"`
	}
	if err := json.Unmarshal(wReady.Body.Bytes(), &ready); err != nil {
		t.Fatalf("/readyz during Redis outage: body %q is not JSON: %v", wReady.Body.String(), err)
	}
	if wReady.Code != http.StatusOK || ready.Status != "ready" || ready.Redis != "degraded" {
		t.Fatalf("/readyz during Redis outage = %d %s, want 200 with status ready and redis degraded", wReady.Code, wReady.Body.String())
	}

	// File upload must fail closed with 503 rather than writing to private memory.
	body, contentType := multipartFileBody(t, "outage.txt", "assistants", []byte("data"))
	wFile := doReplicaHTTP(srv, http.MethodPost, "/v1/files", replicaOwnerToken, body, map[string]string{"Content-Type": contentType})
	if wFile.Code != http.StatusServiceUnavailable {
		t.Fatalf("POST /v1/files during Redis outage = %d %s, want 503", wFile.Code, wFile.Body.String())
	}

	// Async submission must fail closed with 503 rather than falling back to local memory.
	wAsync := doReplicaHTTP(srv, http.MethodPost, "/v1/chat/completions", replicaOwnerToken,
		strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`),
		map[string]string{"Content-Type": "application/json", "x-agentcc-async": "true"},
	)
	if wAsync.Code != http.StatusServiceUnavailable {
		t.Fatalf("POST /v1/chat/completions X-Async during Redis outage = %d %s, want 503", wAsync.Code, wAsync.Body.String())
	}
}

func TestSharedStores_ColdReplicaWaitsForInitialKeySyncBeforeClaimingAsyncJobs(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatalf("redis connect %s: %v", addr, err)
	}
	defer client.Close()

	prefix := "agentcc:cold-sync-test:" + time.Now().Format("150405.000000") + ":"
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		var cursor uint64
		for {
			keys, next, scanErr := client.Redis().Scan(ctx, cursor, prefix+"*", 200).Result()
			if scanErr != nil {
				return
			}
			if len(keys) > 0 {
				_ = client.Redis().Del(ctx, keys...).Err()
			}
			cursor = next
			if cursor == 0 {
				return
			}
		}
	})

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id":      "chatcmpl-cold-sync",
			"object":  "chat.completion",
			"created": time.Now().Unix(),
			"model":   "gpt-4o",
			"choices": []map[string]any{
				{"index": 0, "message": map[string]any{"role": "assistant", "content": "synced answer"}, "finish_reason": "stop"},
			},
			"usage": map[string]any{"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
		})
	}))
	defer upstream.Close()

	// Build cold replica B with ControlPlane startup sync enabled (so it starts
	// with initialSyncDone=false and does NOT yet hold the synced key).
	cfg := config.DefaultConfig()
	cfg.Redis.Prefix = prefix
	cfg.Admin.Token = replicaAdminToken
	cfg.Auth.Enabled = true
	cfg.ControlPlane.URL = "http://control-plane.invalid"
	cfg.ControlPlane.SyncOnStartup = true
	cfg.Providers["openai"] = config.ProviderConfig{
		APIFormat: "openai",
		APIKey:    "fixture-operator-provider",
		BaseURL:   upstream.URL,
		Models:    []string{"gpt-4o"},
	}

	coldKeys := auth.NewKeyStore(cfg.Auth)
	coldOrgs := tenant.NewStore()
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	eng := pipeline.NewEngine(authplugin.New(coldKeys, true))
	coldSrv := New(cfg, "", reg, eng, coldKeys, nil, nil, nil, testModelDBPtr(), coldOrgs, nil, client)
	coldSrv.ready.Store(true)
	t.Cleanup(func() { _ = coldSrv.Shutdown(context.Background()) })

	// Enqueue a job directly in Redis attributed to a control-plane-synced key
	// that coldSrv has not yet received.
	syncedKey := auth.SyncedKey{
		ID:        "cp-key-1",
		Name:      "synced",
		KeyHash:   auth.HashKey("sk-synced-cold-test"),
		Models:    []string{"gpt-4o"},
		Providers: []string{"openai"},
		Metadata:  map[string]string{"org_id": "alpha", "key_type": "internal"},
	}
	job := &async.Job{
		ID:             async.GenerateJobID(),
		Status:         async.StatusQueued,
		OrgID:          "alpha",
		Principal:      "org:alpha",
		SubmitterKeyID: syncedKey.ID,
		SubmitterOrgID: "alpha",
		SubmitterHash:  syncedKey.KeyHash,
		EndpointType:   "chat",
		Metadata:       map[string]string{"key_type": "internal"},
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"wait for sync"`)}},
		},
		CreatedAt: time.Now(),
		TTL:       time.Hour,
		ExpiresAt: time.Now().Add(2 * time.Hour),
	}
	if err := coldSrv.handlers.asyncStore.PutErr(job); err != nil {
		t.Fatalf("PutErr: %v", err)
	}

	// Wait several poll ticks (default 100ms): coldSrv must NOT claim or fail the job.
	time.Sleep(350 * time.Millisecond)
	mid, err := coldSrv.handlers.asyncStore.GetForPrincipalErr(job.ID, "org:alpha")
	if err != nil || mid == nil {
		t.Fatalf("GetForPrincipalErr mid = (%+v, %v)", mid, err)
	}
	if mid.Status != async.StatusQueued {
		t.Fatalf("cold replica prematurely changed queued job status to %q (err=%+v)", mid.Status, mid.Error)
	}

	// Now simulate initial control-plane key sync completing.
	coldKeys.SyncFromHashes([]auth.SyncedKey{syncedKey})
	coldSrv.MarkInitialSyncDone()

	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		got, err := coldSrv.handlers.asyncStore.GetForPrincipalErr(job.ID, "org:alpha")
		if err != nil {
			t.Fatalf("GetForPrincipalErr after sync: %v", err)
		}
		if got != nil && got.Status == async.StatusCompleted {
			return
		}
		if got != nil && got.Status == async.StatusFailed {
			t.Fatalf("job failed after sync: %+v", got.Error)
		}
		time.Sleep(30 * time.Millisecond)
	}
	t.Fatal("queued async job did not complete after initial sync completed")
}
