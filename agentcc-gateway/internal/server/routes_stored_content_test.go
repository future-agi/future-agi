package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// DELETE /-/orgs/{org_id}/stored-content removes one organization's files and
// responses, also from the disk, and answers 200 only when none is left.
func TestRemoveStoredContentOfOneOrganization(t *testing.T) {
	path := t.TempDir()
	srv, stop := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	remove := func(srv *Server, token string) (int, removedContentView) {
		t.Helper()
		w := doReplicaHTTP(srv, http.MethodDelete, "/-/orgs/alpha/stored-content", token, nil, nil)
		var view removedContentView
		if w.Code == http.StatusOK {
			if err := json.Unmarshal(w.Body.Bytes(), &view); err != nil {
				t.Fatal(err)
			}
		}
		return w.Code, view
	}
	mine := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("mine")))
	uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("mine too")))
	theirs := uploadedID(t, uploadFile(t, srv, replicaForeignToken, []byte("theirs")))
	srv.handlers.responsesStore.Put("resp_1", "alpha", []byte(`{"id":"resp_1"}`))
	srv.handlers.responsesStore.Put("resp_1", "beta", []byte(`{"id":"resp_1"}`))
	myBatch, theirBatch := submittedBatch(t, srv, replicaOwnerToken), submittedBatch(t, srv, replicaForeignToken)

	if code, _ := remove(srv, replicaOwnerToken); code != http.StatusUnauthorized {
		t.Fatalf("with an organization's own key: %d", code)
	}
	// A record that cannot be removed: a folder with something in it.
	stuck := filepath.Join(path, "files", statedir.Name(mine)+".rec")
	if err := os.Remove(stuck); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(stuck, "x"), 0o700); err != nil {
		t.Fatal(err)
	}
	if code, _ := remove(srv, replicaAdminToken); code != http.StatusServiceUnavailable {
		t.Fatalf("with a file left: %d", code)
	}
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files", replicaOwnerToken, nil, nil); strings.Count(w.Body.String(), `"file-`) != 1 {
		t.Errorf("files listed with one left: %s", w.Body)
	}
	if err := os.RemoveAll(stuck); err != nil {
		t.Fatal(err)
	}
	if code, view := remove(srv, replicaAdminToken); code != http.StatusOK || view.Files != 1 || view.Batches != 1 || len(view.Expiring) != 0 {
		t.Fatalf("the second try: %d %+v, want the file that was left", code, view)
	}
	if w := uploadFile(t, srv, replicaOwnerToken, []byte("late")); w.Code == http.StatusOK {
		t.Fatal("the organization stores a file after it was removed")
	}
	srv.handlers.responsesStore.Put("resp_2", "alpha", []byte(`{"id":"resp_2"}`))
	if code, _ := callerIdemSubmit(t, srv, replicaOwnerToken, callerIdemBody, ""); code != http.StatusServiceUnavailable {
		t.Errorf("a batch after the removal: %d", code)
	}

	check := func(srv *Server, when string) {
		t.Helper()
		for _, tc := range []struct {
			path, token string
			want        int
		}{
			{"/v1/files/" + mine, replicaOwnerToken, http.StatusNotFound},
			{"/v1/responses/resp_1", replicaOwnerToken, http.StatusNotFound},
			{"/v1/responses/resp_2", replicaOwnerToken, http.StatusNotFound},
			{"/v1/files/" + theirs + "/content", replicaForeignToken, http.StatusOK},
			{"/v1/responses/resp_1", replicaForeignToken, http.StatusOK},
			{"/v1/batches/" + myBatch, replicaOwnerToken, http.StatusNotFound},
			{"/v1/batches/" + theirBatch, replicaForeignToken, http.StatusOK},
		} {
			if w := doReplicaHTTP(srv, http.MethodGet, tc.path, tc.token, nil, nil); w.Code != tc.want {
				t.Errorf("%s: %s = %d, want %d", when, tc.path, w.Code, tc.want)
			}
		}
	}
	check(srv, "after the removal")
	stop()
	srv, _ = newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	check(srv, "after a restart")
}

func TestRemoveStoredContentWithoutAFolder(t *testing.T) {
	for name, want := range map[string]removedContentView{
		"memory": {OrgID: "alpha", Files: 1, Responses: 1, Batches: 1, Expiring: []string{}},
		"redis":  {OrgID: "alpha", Files: 1, Expiring: []string{"batches", "responses"}},
	} {
		t.Run(name, func(t *testing.T) {
			client, prefix := (*redisstate.Client)(nil), "test:stored-content:"
			if name == "redis" {
				addr := os.Getenv("TEST_REDIS_ADDR")
				if addr == "" {
					t.Skip("TEST_REDIS_ADDR is not set")
				}
				client, prefix = batchtest.RedisNamespace(t, addr)
			}
			srv, _ := newSharedStoreReplica(t, "http://127.0.0.1:1", client, prefix)
			mine := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("mine")))
			theirs := uploadedID(t, uploadFile(t, srv, replicaForeignToken, []byte("theirs")))
			srv.handlers.responsesStore.Put("resp_1", "alpha", []byte(`{"id":"resp_1"}`))
			myBatch, theirBatch := submittedBatch(t, srv, replicaOwnerToken), submittedBatch(t, srv, replicaForeignToken)
			w := doReplicaHTTP(srv, http.MethodDelete, "/-/orgs/alpha/stored-content", replicaAdminToken, nil, nil)
			var view removedContentView
			if err := json.Unmarshal(w.Body.Bytes(), &view); err != nil || !reflect.DeepEqual(view, want) {
				t.Fatalf("%d %s, want %+v", w.Code, w.Body, want)
			}
			batchLeft := http.StatusNotFound
			if name == "redis" {
				batchLeft = http.StatusOK // until it expires
			}
			for batch, tc := range map[string]struct {
				token string
				want  int
			}{myBatch: {replicaOwnerToken, batchLeft}, theirBatch: {replicaForeignToken, http.StatusOK}} {
				if w := doReplicaHTTP(srv, http.MethodGet, "/v1/batches/"+batch, tc.token, nil, nil); w.Code != tc.want {
					t.Errorf("a batch after the removal: %d, want %d", w.Code, tc.want)
				}
			}
			if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+mine, replicaOwnerToken, nil, nil); w.Code != http.StatusNotFound {
				t.Errorf("the organization's file: %d", w.Code)
			}
			if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+theirs, replicaForeignToken, nil, nil); w.Code != http.StatusOK {
				t.Errorf("the other organization's file: %d", w.Code)
			}

			if w := uploadFile(t, srv, replicaOwnerToken, []byte("late")); w.Code != http.StatusServiceUnavailable {
				t.Errorf("a late upload: %d %s", w.Code, w.Body)
			}
			uploadedID(t, uploadFile(t, srv, replicaForeignToken, []byte("theirs, too")))
			if w := doReplicaHTTP(srv, http.MethodPost, "/-/orgs/alpha/stored-content/resume", replicaAdminToken, nil, nil); w.Code != http.StatusOK {
				t.Fatalf("the resume: %d %s", w.Code, w.Body)
			}
			uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("again")))
		})
	}
}

// The connector triggers go with the rest, after the files and responses.
func TestRemoveStoredContentTakesTheTriggers(t *testing.T) {
	remove := func(t *testing.T, client *redisstate.Client, prefix string, service *connectortriggers.Service) (removedContentView, string) {
		t.Helper()
		srv, _ := newSharedStoreReplica(t, "http://127.0.0.1:1", client, prefix)
		srv.SetConnectorTriggers(service, nil)
		uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("mine")))
		w := doReplicaHTTP(srv, http.MethodDelete, "/-/orgs/alpha/stored-content", replicaAdminToken, nil, nil)
		var answer struct {
			removedContentView
			Error struct{ Code string }
		}
		if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil || (w.Code == http.StatusOK) != (answer.Error.Code == "") {
			t.Fatalf("%d %s: %v", w.Code, w.Body, err)
		}
		return answer.removedContentView, answer.Error.Code
	}
	t.Run("redis", func(t *testing.T) {
		addr := os.Getenv("TEST_REDIS_ADDR")
		if addr == "" {
			t.Skip("TEST_REDIS_ADDR is not set")
		}
		client, prefix := batchtest.RedisNamespace(t, addr)
		service := &connectortriggers.Service{Store: redisstate.NewConnectorTriggerStore(client, prefix)}
		for _, org := range []string{"alpha", "beta"} {
			if err := service.Update(t.Context(), org, func(state *connectortriggers.State) error {
				state.Jobs["event-1"] = connectortriggers.Job{ID: "event-1", Org: org}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
		}
		t.Cleanup(func() { _, _ = service.RemoveOrg(context.Background(), "beta") })
		if view, code := remove(t, client, prefix, service); code != "" || view.TriggerEvents != 1 || view.Files != 1 {
			t.Fatalf("%q %+v", code, view)
		}
		for org, want := range map[string]int{"alpha": 0, "beta": 1} {
			if state, err := service.Snapshot(t.Context(), org); err != nil || len(state.Jobs) != want {
				t.Errorf("%s: %+v %v, want %d events", org, state, err, want)
			}
		}
	})
	t.Run("a gateway without redis", func(t *testing.T) {
		service := &connectortriggers.Service{Store: redisstate.NewConnectorTriggerStore(nil, "")}
		if view, code := remove(t, nil, "test:stored-content:", service); code != "" || view.TriggerEvents != 0 || view.Files != 1 {
			t.Fatalf("%q %+v", code, view)
		}
	})
	t.Run("a store that fails", func(t *testing.T) {
		if _, code := remove(t, nil, "test:stored-content:", &connectortriggers.Service{Store: failingTriggers{}}); code != codeStoredContentLeft {
			t.Fatalf("code %q", code)
		}
	})
}

type failingTriggers struct {
	connectortriggers.SnapshotStore
}

func (failingTriggers) RemoveOrg(context.Context, string, func([]byte) (jobs, endpoints []string, err error)) error {
	return errors.New("synthetic store failure")
}

// failingRefusal is a Redis that does not take a refusal, or the end of one.
type failingRefusal struct{ on atomic.Bool }

func (f *failingRefusal) DialHook(next redis.DialHook) redis.DialHook { return next }

func (f *failingRefusal) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

func (f *failingRefusal) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if f.on.Load() && strings.Contains(cmd.String(), ":refused") {
			cmd.SetErr(errors.New("not now"))
			return cmd.Err()
		}
		return next(ctx, cmd)
	}
}

func TestStoredContentWhenRedisDoesNotTakeTheRefusal(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	refusal := &failingRefusal{}
	client.Redis().AddHook(refusal)
	srv, _ := newSharedStoreReplica(t, "http://127.0.0.1:1", client, prefix)
	mine := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("mine")))

	refusal.on.Store(true)
	if status, code := removeContent(srv); status != http.StatusServiceUnavailable || code != codeStoredContentLeft {
		t.Errorf("the removal: %d %s", status, code)
	}
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+mine, replicaOwnerToken, nil, nil); w.Code != http.StatusOK {
		t.Errorf("a removal that cannot be complete took the file: %d", w.Code)
	}
	refusal.on.Store(false)
	if status, code := removeContent(srv); status != http.StatusOK {
		t.Fatalf("once Redis takes the refusal: %d %s", status, code)
	}
	refusal.on.Store(true)
	if w := doReplicaHTTP(srv, http.MethodPost, "/-/orgs/alpha/stored-content/resume", replicaAdminToken, nil, nil); w.Code != http.StatusServiceUnavailable {
		t.Errorf("a resume that Redis does not take: %d %s", w.Code, w.Body)
	}
	refusal.on.Store(false)
}

// removeContent asks for the removal of alpha's content and returns the status
// and the error code.
func removeContent(srv *Server) (status int, code string) {
	w := doReplicaHTTP(srv, http.MethodDelete, "/-/orgs/alpha/stored-content", replicaAdminToken, nil, nil)
	var answer struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &answer)
	return w.Code, answer.Error.Code
}

// submittedBatch is a batch of the key that has ended: its item fails.
func submittedBatch(t *testing.T, srv *Server, token string) string {
	t.Helper()
	code, id := callerIdemSubmit(t, srv, token, callerIdemBody, "")
	if code != http.StatusAccepted {
		t.Fatalf("submit = %d", code)
	}
	callerIdemAwait(t, srv, token, id, func(s string) bool { return s == "completed" || s == "failed" })
	return id
}

// leaveFiles makes an earlier gateway keep a file of alpha and one of beta in
// the state folder at path, and returns alpha's file on the disk.
func leaveFiles(t *testing.T, path string) (file string) {
	t.Helper()
	srv, stop := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	mine := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("mine")))
	uploadedID(t, uploadFile(t, srv, replicaForeignToken, []byte("theirs")))
	stop()
	return filepath.Join(path, "files", statedir.Name(mine)+".rec")
}

func TestStoredContentInAFolderLeftBehindByAMoveToRedis(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	path := t.TempDir()
	left := leaveFiles(t, path)

	srv, _ := newSharedStoreReplica(t, "http://127.0.0.1:1", client, prefix)
	srv.cfg.StateDir.Path = path
	inRedis := uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("mine")))
	if status, code := removeContent(srv); status != http.StatusServiceUnavailable || code != codeStateFolderLeftBehind {
		t.Fatalf("with a file in the old folder: %d %s", status, code)
	}
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+inRedis, replicaOwnerToken, nil, nil); w.Code != http.StatusOK {
		t.Errorf("a refused removal took the file in Redis: %d", w.Code)
	}
	content, err := os.ReadFile(left)
	if err != nil {
		t.Fatal(err)
	}

	// A kill during the upload leaves the file under a name that begins so.
	cutOff := filepath.Join(filepath.Dir(left), ".tmp-1")
	if err := os.Rename(left, cutOff); err != nil {
		t.Fatal(err)
	}
	if status, code := removeContent(srv); status != http.StatusServiceUnavailable || code != codeStateFolderLeftBehind {
		t.Fatalf("with an upload that a kill cut off: %d %s", status, code)
	}

	// What cannot be read may be its own.
	for _, unreadable := range []string{left, filepath.Join(path, "responses")} {
		if err := errors.Join(os.RemoveAll(cutOff), os.RemoveAll(unreadable)); err != nil {
			t.Fatal(err)
		}
		if unreadable == left {
			err = os.Mkdir(unreadable, 0o700)
		} else {
			err = os.WriteFile(unreadable, nil, 0o600)
		}
		if err != nil {
			t.Fatal(err)
		}
		if status, code := removeContent(srv); status != http.StatusServiceUnavailable || code != codeStateFolderNotInUse {
			t.Errorf("%s cannot be read: %d %s", unreadable, status, code)
		}
		if err := os.Remove(unreadable); err != nil {
			t.Fatal(err)
		}
	}

	// Cut off before it says whose it is.
	if err := os.WriteFile(cutOff, content[:bytes.Index(content, []byte("alpha"))+2], 0o600); err != nil {
		t.Fatal(err)
	}
	w := doReplicaHTTP(srv, http.MethodDelete, "/-/orgs/alpha/stored-content", replicaAdminToken, nil, nil)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"damaged_left":1`) {
		t.Fatalf("once the old folder holds none of its files: %d %s", w.Code, w.Body)
	}
	if records, _, err := statedir.RecordsOf(path, "beta", "files"); records != 1 || err != nil {
		t.Errorf("the other organization's files in the old folder: %d, %v", records, err)
	}
}

func TestStoredContentInAFolderTheGatewayCouldNotUse(t *testing.T) {
	path := t.TempDir()
	left := leaveFiles(t, path)
	srv, _ := newSharedStoreReplica(t, "http://127.0.0.1:1", nil, "test:stored-content:")
	srv.cfg.StateDir.Path = path // set, and not opened: UseStateDir was not called
	if status, code := removeContent(srv); status != http.StatusServiceUnavailable || code != codeStateFolderNotInUse {
		t.Fatalf("with a folder that is not in use: %d %s", status, code)
	}
	if _, err := os.Stat(left); err != nil {
		t.Errorf("the file in the folder: %v", err)
	}
}

func TestStoredContentWithAFileTheStartCouldNotRead(t *testing.T) {
	path := t.TempDir()
	left := leaveFiles(t, path)
	content, err := os.ReadFile(left)
	if err != nil {
		t.Fatal(err)
	}
	// A folder in place of the file opens, and then cannot be read.
	if err := errors.Join(os.Remove(left), os.Mkdir(left, 0o700)); err != nil {
		t.Fatal(err)
	}
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	if status, code := removeContent(srv); status != http.StatusServiceUnavailable || code != codeStoredContentLeft {
		t.Fatalf("with a file that cannot be read: %d %s", status, code)
	}
	if err := errors.Join(os.Remove(left), os.WriteFile(left, content, 0o600)); err != nil {
		t.Fatal(err)
	}
	if status, code := removeContent(srv); status != http.StatusOK {
		t.Fatalf("once it can be read: %d %s", status, code)
	}
	if _, err := os.Stat(left); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the file is still on the disk: %v", err)
	}
}

// The erase did not happen after all: the organization works as before.
func TestStoredContentIsTakenAgainAfterAResume(t *testing.T) {
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", t.TempDir(), 1<<20)
	if status, code := removeContent(srv); status != http.StatusOK {
		t.Fatalf("the removal: %d %s", status, code)
	}
	if w := uploadFile(t, srv, replicaOwnerToken, []byte("early")); w.Code == http.StatusOK {
		t.Fatal("the organization stores a file after it was removed")
	}
	resume := "/-/orgs/alpha/stored-content/resume"
	if w := doReplicaHTTP(srv, http.MethodPost, resume, replicaOwnerToken, nil, nil); w.Code != http.StatusUnauthorized {
		t.Fatalf("with an organization's own key: %d", w.Code)
	}
	if w := doReplicaHTTP(srv, http.MethodPost, resume, replicaAdminToken, nil, nil); w.Code != http.StatusOK {
		t.Fatalf("the resume: %d %s", w.Code, w.Body)
	}
	uploadedID(t, uploadFile(t, srv, replicaOwnerToken, []byte("again")))
	srv.handlers.responsesStore.Put("resp_1", "alpha", []byte(`{"id":"resp_1"}`))
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/responses/resp_1", replicaOwnerToken, nil, nil); w.Code != http.StatusOK {
		t.Errorf("a new response: %d", w.Code)
	}
}

// A gateway whose folder for batches cannot be used must not say that they are
// removed: they come back when it can.
func TestStoredContentWithAFolderForBatchesThatIsNotInUse(t *testing.T) {
	path := t.TempDir()
	before, stop := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	id := submittedBatch(t, before, replicaOwnerToken)
	stop()
	srv, _ := newStateDirServer(t, "http://127.0.0.1:1", path, 1<<20)
	srv.cfg.StateDir.Path = path
	onDisk := srv.batchProcessor
	srv.batchProcessor = srv.newBatchProcessor(nil)
	defer srv.batchProcessor.Stop()
	if status, code := removeContent(srv); status != http.StatusServiceUnavailable || code != codeStateFolderNotInUse {
		t.Errorf("with a batch in the folder that is not in use: %d %s", status, code)
	}
	srv.batchProcessor.Stop()
	srv.batchProcessor = onDisk
	if status, code := removeContent(srv); status != http.StatusOK {
		t.Errorf("with the folder in use: %d %s", status, code)
	}
	if left, err := os.ReadDir(filepath.Join(path, "batches")); err != nil || len(left) != 0 {
		t.Errorf("files left of %s: %v, %v", id, left, err)
	}
}
