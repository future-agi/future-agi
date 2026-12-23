package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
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
	if err := os.RemoveAll(stuck); err != nil {
		t.Fatal(err)
	}
	if code, view := remove(srv, replicaAdminToken); code != http.StatusOK || view.Files != 1 {
		t.Fatalf("the second try: %d %+v, want the file that was left", code, view)
	}
	if w := uploadFile(t, srv, replicaOwnerToken, []byte("late")); w.Code == http.StatusOK {
		t.Fatal("the organization stores a file after it was removed")
	}
	srv.handlers.responsesStore.Put("resp_2", "alpha", []byte(`{"id":"resp_2"}`))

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
		"memory": {OrgID: "alpha", Files: 1, Responses: 1},
		"redis":  {OrgID: "alpha", Files: 1, Expiring: []string{"responses"}},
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
			w := doReplicaHTTP(srv, http.MethodDelete, "/-/orgs/alpha/stored-content", replicaAdminToken, nil, nil)
			var view removedContentView
			if err := json.Unmarshal(w.Body.Bytes(), &view); err != nil || !reflect.DeepEqual(view, want) {
				t.Fatalf("%d %s, want %+v", w.Code, w.Body, want)
			}
			if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+mine, replicaOwnerToken, nil, nil); w.Code != http.StatusNotFound {
				t.Errorf("the organization's file: %d", w.Code)
			}
			if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files/"+theirs, replicaForeignToken, nil, nil); w.Code != http.StatusOK {
				t.Errorf("the other organization's file: %d", w.Code)
			}
		})
	}
}
