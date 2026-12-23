package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

func newStateDirServer(t *testing.T, upstreamURL, path string, maxBytes int64) (srv *Server, stop func()) {
	t.Helper()
	srv, shutdown := newSharedStoreReplica(t, upstreamURL, nil, "test:state-dir:")
	root, err := statedir.Open(path, maxBytes)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	if err := srv.UseStateDir(root); err != nil {
		t.Fatal(err)
	}
	return srv, func() {
		_ = shutdown()
		root.Close()
	}
}

func uploadFile(t *testing.T, srv *Server, token string, content []byte) *httptest.ResponseRecorder {
	t.Helper()
	body, contentType := multipartFileBody(t, "batch.jsonl", "batch", content)
	return doReplicaHTTP(srv, http.MethodPost, "/v1/files", token, body, map[string]string{"Content-Type": contentType})
}

func TestStateDirKeepsFilesAndResponsesOverARestart(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"kept answer"}]}],"usage":{"input_tokens":3,"output_tokens":4,"total_tokens":7}}`))
	}))
	defer upstream.Close()
	path := t.TempDir()

	before, stop := newStateDirServer(t, upstream.URL, path, 1<<20)
	uploaded := uploadFile(t, before, replicaOwnerToken, []byte("row 1\nrow 2\n"))
	var file models.FileObject
	if err := json.Unmarshal(uploaded.Body.Bytes(), &file); err != nil || file.ID == "" {
		t.Fatalf("upload: %d %s", uploaded.Code, uploaded.Body)
	}
	jsonBody := map[string]string{"Content-Type": "application/json"}
	if w := doReplicaHTTP(before, http.MethodPost, "/v1/responses", replicaOwnerToken, strings.NewReader(`{"model":"gpt-4o","input":"hello"}`), jsonBody); w.Code != http.StatusOK {
		t.Fatalf("create response: %d %s", w.Code, w.Body)
	}
	stop()

	after, _ := newStateDirServer(t, upstream.URL, path, 1<<20)
	for _, tc := range []struct{ path, want string }{
		{"/v1/files", file.ID},
		{"/v1/files/" + file.ID, "batch.jsonl"},
		{"/v1/files/" + file.ID + "/content", "row 1\nrow 2\n"},
		{"/v1/responses/resp_1", "kept answer"},
	} {
		if w := doReplicaHTTP(after, http.MethodGet, tc.path, replicaOwnerToken, nil, nil); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), tc.want) {
			t.Errorf("GET %s after the restart: %d %s", tc.path, w.Code, w.Body)
		}
		if w := doReplicaHTTP(after, http.MethodGet, tc.path, replicaForeignToken, nil, nil); strings.Contains(w.Body.String(), tc.want) {
			t.Errorf("GET %s after the restart gives another organization %s", tc.path, w.Body)
		}
	}
	if w := doReplicaHTTP(after, http.MethodPost, "/v1/responses", replicaOwnerToken, strings.NewReader(`{"model":"gpt-4o","input":"go on","previous_response_id":"resp_1"}`), jsonBody); w.Code != http.StatusOK {
		t.Errorf("continue the response after the restart: %d %s", w.Code, w.Body)
	}
}

func TestStateDirKeepsBatchesOverARestart(t *testing.T) {
	up := startHookUpstream(t, 0)
	path := t.TempDir()
	batches := func(srv *Server, want string) string {
		t.Helper()
		w := doReplicaHTTP(srv, http.MethodGet, want, replicaOwnerToken, nil, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("GET %s: %d %s", want, w.Code, w.Body)
		}
		return w.Body.String()
	}

	before, stop := newStateDirServer(t, up.URL, path, 1<<20)
	code, id := callerIdemSubmit(t, before, replicaOwnerToken, callerIdemBody, "retry-1")
	if code != http.StatusAccepted {
		t.Fatalf("submit = %d", code)
	}
	callerIdemAwait(t, before, replicaOwnerToken, id, func(s string) bool { return s == "completed" })
	want := batches(before, "/v1/batches/"+id)
	stop()
	calls := up.calls.Load()

	after, _ := newStateDirServer(t, up.URL, path, 1<<20)
	if got := batches(after, "/v1/batches/"+id); got != want {
		t.Errorf("after the restart:\n%s\nbefore:\n%s", got, want)
	}
	if got := batches(after, "/v1/batches"); !strings.Contains(got, id) {
		t.Errorf("the listing after the restart: %s", got)
	}
	if w := doReplicaHTTP(after, http.MethodGet, "/v1/batches/"+id, replicaForeignToken, nil, nil); w.Code != http.StatusNotFound {
		t.Errorf("another organization: %d %s", w.Code, w.Body)
	}
	if code, again := callerIdemSubmit(t, after, replicaOwnerToken, callerIdemBody, "retry-1"); code != http.StatusAccepted || again != id {
		t.Errorf("a retry under the same key: %d %s, want the batch %s", code, again, id)
	}
	config := doReplicaHTTP(after, http.MethodGet, "/-/config", replicaAdminToken, nil, nil).Body.String()
	for _, want := range []string{`"storage":"disk"`, `"result_retention_s":86400`} {
		if !strings.Contains(config, want) {
			t.Errorf("/-/config does not say %s", want)
		}
	}
	if got := up.calls.Load(); got != calls {
		t.Errorf("the model was called %d more times after the restart", got-calls)
	}
}

func TestStateDirFullAnswers(t *testing.T) {
	const block = 4 << 10
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", t.TempDir(), 16*block)
	if w := uploadFile(t, srv, replicaOwnerToken, make([]byte, 5*block)); w.Code != http.StatusRequestEntityTooLarge || !strings.Contains(w.Body.String(), "file_too_large") {
		t.Errorf("a file over the limit: %d %s", w.Code, w.Body)
	}
	if w := uploadFile(t, srv, replicaOwnerToken, make([]byte, 4*block)); w.Code != http.StatusOK {
		t.Fatalf("upload: %d %s", w.Code, w.Body)
	}
	w := uploadFile(t, srv, replicaOwnerToken, []byte("x"))
	if w.Code != http.StatusRequestEntityTooLarge || !strings.Contains(w.Body.String(), "file_storage_full") {
		t.Errorf("over the organization's share: %d %s", w.Code, w.Body)
	}
	if strings.Contains(w.Body.String(), "expire") {
		t.Errorf("the answer promises that files expire: %s", w.Body)
	}
	if w := uploadFile(t, srv, replicaForeignToken, make([]byte, 3*block)); w.Code != http.StatusInsufficientStorage || !strings.Contains(w.Body.String(), "file_storage_full") {
		t.Errorf("over the gateway's limit: %d %s", w.Code, w.Body)
	}
}
