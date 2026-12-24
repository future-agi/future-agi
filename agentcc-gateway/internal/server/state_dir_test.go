package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// newStateDirServer gives the folder to a server as main does: nothing else
// refers to it.
func newStateDirServer(t *testing.T, upstreamURL, path string, maxBytes int64) (srv *Server, stop func()) {
	t.Helper()
	srv, shutdown := newSharedStoreReplica(t, upstreamURL, nil, "test:state-dir:")
	root, err := statedir.Open(path, maxBytes)
	if err != nil {
		t.Fatal(err)
	}
	if err := srv.UseStateDir(root); err != nil {
		t.Fatal(err)
	}
	return srv, func() {
		t.Helper()
		if err := shutdown(); err != nil {
			t.Fatal(err)
		}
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

func TestTheServerHoldsItsStateDirUntilItHasShutDown(t *testing.T) {
	path := t.TempDir()
	srv, stop := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	for range 5 {
		runtime.GC()
		time.Sleep(5 * time.Millisecond) // a file nobody refers to is closed in the background
	}
	if _, err := statedir.Open(path, 1<<20); !errors.Is(err, statedir.ErrInUse) {
		t.Fatalf("a second gateway on the folder of a running one: %v", err)
	}
	srv.onCloseStep = func(step string) {
		if _, err := statedir.Open(path, 1<<20); !errors.Is(err, statedir.ErrInUse) {
			t.Errorf("a second gateway during the shutdown (after %s): %v", step, err)
		}
	}
	stop()
	root, err := statedir.Open(path, 1<<20)
	if err != nil {
		t.Fatalf("the next gateway after the shutdown: %v", err)
	}
	root.Close()
}

func uploadedID(t *testing.T, w *httptest.ResponseRecorder) string {
	t.Helper()
	var file models.FileObject
	if err := json.Unmarshal(w.Body.Bytes(), &file); err != nil || w.Code != http.StatusOK || file.ID == "" {
		t.Fatalf("upload: %d %s", w.Code, w.Body)
	}
	return file.ID
}

func TestStateDirFileDetailsAreAnsweredWithoutTheDisk(t *testing.T) {
	path := t.TempDir()
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	id := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("rows")))
	if err := os.RemoveAll(filepath.Join(path, "files")); err != nil {
		t.Fatal(err)
	}
	var calls sync.WaitGroup
	for range 20 {
		calls.Go(func() {
			if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+id, replicaOwnerToken, nil, nil); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "batch.jsonl") {
				t.Errorf("details: %d %s", w.Code, w.Body)
			}
		})
	}
	calls.Wait()
}

// discardedAnswer takes an answer without keeping it.
type discardedAnswer struct {
	header http.Header
	code   int
	bytes  int64
}

func (a *discardedAnswer) Header() http.Header  { return a.header }
func (a *discardedAnswer) WriteHeader(code int) { a.code = code }
func (a *discardedAnswer) Write(b []byte) (int, error) {
	a.bytes += int64(len(b))
	return len(b), nil
}

func TestStateDirDownloadIsNotReadIntoMemory(t *testing.T) {
	const size, atOnce = 32 << 20, 20
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", t.TempDir(), 8*size)
	id := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, make([]byte, size)))

	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	var downloads sync.WaitGroup
	for range atOnce {
		downloads.Go(func() {
			req := httptest.NewRequest(http.MethodGet, "/v1/files/"+id+"/content", nil)
			req.RemoteAddr = "198.51.100.10:42000"
			req.Header.Set("Authorization", "Bearer "+replicaOwnerToken)
			answer := &discardedAnswer{header: http.Header{}}
			srv.httpServer.Handler.ServeHTTP(answer, req)
			if answer.code != http.StatusOK || answer.bytes != size {
				t.Errorf("download: %d, %d bytes", answer.code, answer.bytes)
			}
			if length := answer.header.Get("Content-Length"); length != strconv.Itoa(size) {
				t.Errorf("Content-Length %q, want %d", length, size)
			}
		})
	}
	downloads.Wait()
	runtime.ReadMemStats(&after)
	if used := after.TotalAlloc - before.TotalAlloc; used > size/4 {
		t.Errorf("%d downloads of %d bytes at once took %d bytes of memory", atOnce, size, used)
	}
}

// An expired response that an earlier gateway left takes no space for long,
// although nobody asks for it. One that has not expired stays.
func TestARunningGatewayRemovesExpiredResponsesFromItsStateDir(t *testing.T) {
	path := t.TempDir()
	root, err := statedir.Open(path, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := root.Dir("responses", responsesStatePercent)
	if err != nil {
		t.Fatal(err)
	}
	responses.NewDirStore(dir, time.Nanosecond).Put("resp_old", "alpha", []byte(`{"id":"resp_old"}`))
	responses.NewDirStore(dir, time.Hour).Put("resp_new", "alpha", []byte(`{"id":"resp_new"}`))
	if err := root.Close(); err != nil {
		t.Fatal(err)
	}
	onDisk := func(id string) bool {
		_, err := os.Stat(filepath.Join(path, "responses", statedir.Name("alpha", id)+".rec"))
		return err == nil
	}
	if !onDisk("resp_old") || !onDisk("resp_new") {
		t.Fatal("the earlier gateway left no records")
	}

	srv, stop := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	srv.httpServer.Addr = "127.0.0.1:0"
	srv.cleanEvery = 5 * time.Millisecond
	ended := make(chan error, 1)
	go func() { ended <- srv.Start() }()
	for deadline := time.Now().Add(10 * time.Second); onDisk("resp_old"); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the expired response is still on the disk")
		}
	}
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/responses/resp_new", replicaOwnerToken, nil, nil); w.Code != http.StatusOK || !onDisk("resp_new") {
		t.Errorf("a response that has not expired: %d %s, on the disk: %v", w.Code, w.Body, onDisk("resp_new"))
	}
	stop()
	if err := <-ended; err != nil {
		t.Errorf("Start: %v", err)
	}
}

func TestStateDirNeverSendsACutOffFile(t *testing.T) {
	path := t.TempDir()
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	id := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("row 1\nrow 2\n")))
	record := filepath.Join(path, "files", statedir.Name(id)+".rec")
	info, err := os.Stat(record)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Truncate(record, info.Size()-3); err != nil {
		t.Fatal(err)
	}
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+id+"/content", replicaOwnerToken, nil, nil); w.Code != http.StatusGone || !strings.Contains(w.Body.String(), "file_damaged") || strings.Contains(w.Body.String(), "row") {
		t.Errorf("a file that lost its end: %d %s", w.Code, w.Body)
	}
	if w := doReplicaHTTP(srv, http.MethodDelete, "/v1/files/"+id, replicaOwnerToken, nil, nil); w.Code != http.StatusOK {
		t.Errorf("delete it: %d %s", w.Code, w.Body)
	}
}

func TestStateDirNeverSendsACutOffResponse(t *testing.T) {
	path := t.TempDir()
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	srv.handlers.responsesStore.PutBound("resp_1", "alpha", "", []byte(`{"id":"resp_1"}`))
	if err := os.Truncate(filepath.Join(path, "responses", statedir.Name("alpha", "resp_1")+".rec"), 150); err != nil {
		t.Fatal(err)
	}
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/responses/resp_1", replicaOwnerToken, nil, nil); w.Code != http.StatusGone || !strings.Contains(w.Body.String(), "response_damaged") {
		t.Errorf("a response that lost its end: %d %s", w.Code, w.Body)
	}
}

// A gateway that serves removes expired responses from the disk by itself.
func TestAServingGatewayRemovesExpiredResponsesFromTheDisk(t *testing.T) {
	path := t.TempDir()
	root, err := statedir.Open(path, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := root.Dir("responses", responsesStatePercent)
	if err != nil {
		t.Fatal(err)
	}
	responses.NewDirStore(dir, time.Millisecond).PutBound("old", "alpha", "", []byte("an old answer"))
	if err := root.Close(); err != nil {
		t.Fatal(err)
	}
	record := filepath.Join(path, "responses", statedir.Name("alpha", "old")+".rec")
	if _, err := os.Stat(record); err != nil {
		t.Fatal(err)
	}

	usual := cleanResponsesEvery
	cleanResponsesEvery = 10 * time.Millisecond
	t.Cleanup(func() { cleanResponsesEvery = usual })
	srv, stop := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	srv.httpServer.Addr = "127.0.0.1:0"
	served := make(chan error, 1)
	go func() { served <- srv.Start() }()
	for deadline := time.Now().Add(20 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if _, err := os.Stat(record); errors.Is(err, os.ErrNotExist) {
			break
		}
		if time.Now().After(deadline) {
			t.Error("the expired answer is still on the disk")
			break
		}
	}
	stop()
	if err := <-served; err != nil {
		t.Fatal(err)
	}
}

func TestStateDirManySmallFilesLeaveOthersRoom(t *testing.T) {
	const block = statedir.BlockBytes
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", t.TempDir(), 32*block)
	uploaded := 0
	var refused *httptest.ResponseRecorder
	for refused == nil && uploaded < 100 {
		if w := uploadFile(t, srv, replicaOwnerToken, []byte("x")); w.Code == http.StatusOK {
			uploaded++
		} else {
			refused = w
		}
	}
	// A quarter of the folder, one block for each file.
	if uploaded != 8 || refused.Code != http.StatusRequestEntityTooLarge || !strings.Contains(refused.Body.String(), "would exceed 32KB") {
		t.Errorf("%d files, then %d %s", uploaded, refused.Code, refused.Body)
	}
	if w := uploadFile(t, srv, replicaForeignToken, []byte("x")); w.Code != http.StatusOK {
		t.Errorf("another organization: %d %s", w.Code, w.Body)
	}
}

func TestStateDirFullAnswers(t *testing.T) {
	const block = statedir.BlockBytes
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", t.TempDir(), 32*block)
	if w := uploadFile(t, srv, replicaOwnerToken, make([]byte, 7*block)); w.Code != http.StatusRequestEntityTooLarge || !strings.Contains(w.Body.String(), "file_too_large") || !strings.Contains(w.Body.String(), "24KB") {
		t.Errorf("a file over the limit: %d %s", w.Code, w.Body)
	}
	for range 2 {
		if w := uploadFile(t, srv, replicaOwnerToken, make([]byte, 3*block)); w.Code != http.StatusOK {
			t.Fatalf("upload: %d %s", w.Code, w.Body)
		}
	}
	w := uploadFile(t, srv, replicaOwnerToken, []byte("x"))
	if w.Code != http.StatusRequestEntityTooLarge || !strings.Contains(w.Body.String(), "file_storage_full") {
		t.Errorf("over the organization's share: %d %s", w.Code, w.Body)
	}
	if strings.Contains(w.Body.String(), "expire") {
		t.Errorf("the answer promises that files expire: %s", w.Body)
	}
	for range 2 { // a third organization takes the rest
		if _, err := srv.handlers.fileStore.UploadErr("gamma", "a", "batch", make([]byte, 3*block)); err != nil {
			t.Fatal(err)
		}
	}
	if w := uploadFile(t, srv, replicaForeignToken, []byte("x")); w.Code != http.StatusInsufficientStorage || !strings.Contains(w.Body.String(), "file_storage_full") || !strings.Contains(w.Body.String(), "more room") {
		t.Errorf("over the gateway's limit: %d %s", w.Code, w.Body)
	}
}
