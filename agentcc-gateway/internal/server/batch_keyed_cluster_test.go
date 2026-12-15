package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// clusterSubmitKeyed submits body on srv as the first org's person with an
// Idempotency-Key, and returns the batch id it answers.
func clusterSubmitKeyed(t *testing.T, srv *Server, body, key string) string {
	t.Helper()
	env, grant, _ := signedAs733(http.MethodPost, "/-/batches", body, "batch", delegated733Org, delegated733User, delegated733Secret, time.Now().Unix())
	r := httptest.NewRequest(http.MethodPost, "/-/batches", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set(auth.EnvelopeHeader, env)
	r.Header.Set(auth.GrantHeader, grant)
	r.Header.Set(batchIdempotencyKeyHeader, key)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	var out struct {
		ID string `json:"batch_id"`
	}
	if w.Code != http.StatusAccepted || json.Unmarshal(w.Body.Bytes(), &out) != nil || out.ID == "" {
		t.Fatalf("keyed submit: %d %s", w.Code, w.Body.String())
	}
	return out.ID
}

// awaitClusterStatus waits until the delegated get of id on srv answers want.
func awaitClusterStatus(t *testing.T, srv *Server, id, want string) {
	t.Helper()
	deadline := time.Now().Add(clusterWait)
	for {
		status, _ := clusterRead(srv, id)
		if status == want {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("batch %s reads %q, want %q within %s", id, status, want, clusterWait)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// A batch submitted with an Idempotency-Key on one replica is one batch on
// every replica: its items run as the submitter (they reach the org's
// provider), it reads completed on both replicas once it ends, and the same
// key sent to the other replica answers the same batch and runs nothing again.
func TestClusterKeyedBatchIsOneBatchOnEveryReplica(t *testing.T) {
	rig := newClusterBatchRig(t)
	rig.upA.releaseAll()
	rig.upB.releaseAll()

	id := clusterSubmitKeyed(t, rig.a, running733Body, "order-cluster-1")
	awaitClusterStatus(t, rig.a, id, "completed")
	awaitClusterStatus(t, rig.b, id, "completed")
	ran := rig.upA.count.Load() + rig.upB.count.Load()
	if ran != 2 {
		t.Fatalf("the providers got %d item calls for 2 items", ran)
	}

	if again := clusterSubmitKeyed(t, rig.b, running733Body, "order-cluster-1"); again != id {
		t.Fatalf("the same key on the other replica answered batch %s, want %s", again, id)
	}
	awaitClusterStatus(t, rig.b, id, "completed")
	if after := rig.upA.count.Load() + rig.upB.count.Load(); after != ran {
		t.Fatalf("the resubmit ran %d more item calls, want none", after-ran)
	}
}
