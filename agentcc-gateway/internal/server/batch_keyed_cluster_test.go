package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// clusterSubmitKeyedGrant returns the batch ID and the grant used to submit it.
func clusterSubmitKeyedGrant(t *testing.T, srv *Server, body, key string) (string, string, []string) {
	t.Helper()
	env, grant, fields := signedAs733(http.MethodPost, "/-/batches", body, "batch", delegated733Org, delegated733User, delegated733Secret, time.Now().Unix())
	id := acceptedKeyedBatch(t, clusterPostKeyed(srv, body, key, env, grant), "processing")
	return id, grant, fields
}

func clusterPostKeyed(srv *Server, body, key, envelope, grant string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, "/-/batches", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set(auth.EnvelopeHeader, envelope)
	r.Header.Set(auth.GrantHeader, grant)
	r.Header.Set(batchIdempotencyKeyHeader, key)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func clusterRetryKeyed(srv *Server, body, key, grant string, fields []string) *httptest.ResponseRecorder {
	next := append([]string(nil), fields...)
	now := time.Now().Unix()
	next[7] = strconv.FormatInt(now, 10)
	next[8] = strconv.FormatInt(now+60, 10)
	next[9] = nonce733()
	next[17] = digest733(body)
	return clusterPostKeyed(srv, body, key, wire733(next, delegated733Secret), grant)
}

func acceptedKeyedBatch(t *testing.T, w *httptest.ResponseRecorder, wantStatus string) string {
	t.Helper()
	var out struct {
		ID     string `json:"batch_id"`
		Status string `json:"status"`
	}
	if w.Code != http.StatusAccepted || json.Unmarshal(w.Body.Bytes(), &out) != nil || out.ID == "" || out.Status != wantStatus {
		t.Fatalf("keyed submit: %d %s, want 202 with status %s", w.Code, w.Body.String(), wantStatus)
	}
	return out.ID
}

func keyedClusterRedisKey(rig *clusterBatchRig, id, part string) string {
	return rig.prefix + "batch:v2:{" + id + "}:" + part
}

func interruptKeyedClusterOwner(t *testing.T, rig *clusterBatchRig, id string) {
	t.Helper()
	rig.clientOfA.Close()
	removed, err := rig.admin.Redis().Del(context.Background(), keyedClusterRedisKey(rig, id, "lease")).Result()
	if err != nil || removed != 1 {
		t.Fatalf("expire lease for %s: removed %d, %v", id, removed, err)
	}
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

	id, _, _ := clusterSubmitKeyedGrant(t, rig.a, running733Body, "order-cluster-1")
	awaitClusterStatus(t, rig.a, id, "completed")
	awaitClusterStatus(t, rig.b, id, "completed")
	ran := rig.upA.count.Load() + rig.upB.count.Load()
	if ran != 2 {
		t.Fatalf("the providers got %d item calls for 2 items", ran)
	}

	_, freshGrant, freshFields := signedAs733(http.MethodPost, "/-/batches", running733Body, "batch", delegated733Org, delegated733User, delegated733Secret, time.Now().Unix())
	if again := acceptedKeyedBatch(t, clusterRetryKeyed(rig.b, running733Body, "order-cluster-1", freshGrant, freshFields), "completed"); again != id {
		t.Fatalf("the same key on the other replica answered batch %s, want %s", again, id)
	}
	awaitClusterStatus(t, rig.b, id, "completed")
	if after := rig.upA.count.Load() + rig.upB.count.Load(); after != ran {
		t.Fatalf("the resubmit ran %d more item calls, want none", after-ran)
	}
}

// A matching retry on another replica claims the batch and runs as the
// verified submitter. The first result is preserved, the in-flight item is
// recorded as interrupted, and one remaining item reaches the second provider.
func TestClusterKeyedRetryResumesRemainingItems(t *testing.T) {
	rig := newClusterBatchRig(t)
	body := `{"requests":[` + delegated733Body + `,` + delegated733Body + `,` + delegated733Body + `],"max_concurrency":1}`
	id, grant, fields := clusterSubmitKeyedGrant(t, rig.a, body, "resume-cluster-1")
	rig.upA.awaitArrival(t, "the first item")
	rig.upA.letOneThrough(t)
	rig.upA.awaitArrival(t, "the second item")
	ctx, cancel := context.WithTimeout(context.Background(), clusterWait)
	defer cancel()
	for {
		stored, err := rig.admin.Redis().HExists(ctx, keyedClusterRedisKey(rig, id, "res"), "0").Result()
		if err != nil {
			t.Fatalf("wait for the first result: %v", err)
		}
		if stored {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	interruptKeyedClusterOwner(t, rig, id)

	changed := strings.Replace(body, `"max_concurrency":1`, `"max_concurrency":2`, 1)
	if w := clusterRetryKeyed(rig.b, changed, "resume-cluster-1", grant, fields); w.Code != http.StatusUnprocessableEntity {
		t.Fatalf("retry with different concurrency: %d %s", w.Code, w.Body.String())
	}
	w := clusterRetryKeyed(rig.b, body, "resume-cluster-1", grant, fields)
	if got := acceptedKeyedBatch(t, w, "processing"); got != id {
		t.Fatalf("matching retry id %s, want %s", got, id)
	}
	rig.upB.awaitArrival(t, "the remaining item")
	rig.upA.releaseAll()
	rig.upB.releaseAll()
	awaitClusterStatus(t, rig.b, id, "completed")
	if got := rig.upA.count.Load() + rig.upB.count.Load(); got != 3 {
		t.Fatalf("providers received %d calls for 3 items", got)
	}
	if got := rig.upB.count.Load(); got != 1 {
		t.Fatalf("the resumed replica dispatched %d items, want 1", got)
	}
	w = asOrg733(rig.b, http.MethodGet, getPath733(id), "", "", delegated733Org, delegated733User)
	var finished struct {
		Results []struct {
			Index  int    `json:"index"`
			Status string `json:"status"`
			Error  string `json:"error"`
		} `json:"results"`
	}
	if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &finished) != nil || len(finished.Results) != 3 {
		t.Fatalf("resumed results: %d %s", w.Code, w.Body.String())
	}
	for i, want := range []string{"success", "error", "success"} {
		result := finished.Results[i]
		if result.Index != i || result.Status != want {
			t.Errorf("result %d: %+v, want %s", i, result, want)
		}
	}
	if got := finished.Results[1].Error; !strings.HasPrefix(got, "interrupted:") {
		t.Errorf("in-flight item error %q, want interrupted", got)
	}
}

// Concurrent matching retries all answer the same record and one replica
// dispatches each remaining item once.
func TestClusterKeyedConcurrentRetriesDispatchOnce(t *testing.T) {
	rig := newClusterBatchRig(t)
	body := `{"requests":[` + delegated733Body + `,` + delegated733Body + `],"max_concurrency":1}`
	id, grant, fields := clusterSubmitKeyedGrant(t, rig.a, body, "resume-cluster-concurrent")
	rig.upA.awaitArrival(t, "the first item")
	interruptKeyedClusterOwner(t, rig, id)

	const retries = 6
	var responses [retries]*httptest.ResponseRecorder
	var wg sync.WaitGroup
	start := make(chan struct{})
	for i := range responses {
		wg.Go(func() {
			<-start
			responses[i] = clusterRetryKeyed(rig.b, body, "resume-cluster-concurrent", grant, fields)
		})
	}
	close(start)
	wg.Wait()
	for i, w := range responses {
		if got := acceptedKeyedBatch(t, w, "processing"); got != id {
			t.Fatalf("retry %d: batch id %s, want %s", i, got, id)
		}
	}
	rig.upB.awaitArrival(t, "the remaining concurrent retry item")
	rig.upA.releaseAll()
	rig.upB.releaseAll()
	awaitClusterStatus(t, rig.b, id, "completed")
	if got := rig.upA.count.Load() + rig.upB.count.Load(); got != 2 {
		t.Fatalf("providers received %d calls for 2 items", got)
	}
	if got := rig.upB.count.Load(); got != 1 {
		t.Fatalf("concurrent retries dispatched %d remaining items, want 1", got)
	}
}

// A retry with a fresh grant returns the stored batch without dispatching, and
// a retry after that grant is revoked is rejected before any remaining item runs.
func TestClusterKeyedRetryHandlesFreshAndRevokedCallers(t *testing.T) {
	t.Run("foreign", func(t *testing.T) {
		rig := newClusterBatchRig(t)
		body := `{"requests":[` + delegated733Body + `,` + delegated733Body + `],"max_concurrency":1}`
		id, _, _ := clusterSubmitKeyedGrant(t, rig.a, body, "resume-cluster-foreign")
		rig.upA.awaitArrival(t, "the first item")
		interruptKeyedClusterOwner(t, rig, id)
		_, foreignGrant, foreignFields := signedAs733(http.MethodPost, "/-/batches", body, "batch", delegated733Org, delegated733User, delegated733Secret, time.Now().Unix())
		w := clusterRetryKeyed(rig.b, body, "resume-cluster-foreign", foreignGrant, foreignFields)
		if got := acceptedKeyedBatch(t, w, "processing"); got != id {
			t.Fatalf("foreign retry id %s, want %s", got, id)
		}
		if got := rig.upB.count.Load(); got != 0 {
			t.Fatalf("foreign retry dispatched %d items", got)
		}
		rig.upA.releaseAll()
	})

	t.Run("revoked", func(t *testing.T) {
		rig := newClusterBatchRig(t)
		body := `{"requests":[` + delegated733Body + `,` + delegated733Body + `],"max_concurrency":1}`
		id, grant, fields := clusterSubmitKeyedGrant(t, rig.a, body, "resume-cluster-revoked")
		rig.upA.awaitArrival(t, "the first item")
		interruptKeyedClusterOwner(t, rig, id)
		grantID := strings.TrimPrefix(fields[14], "grant:")
		rig.b.keyStore.SyncDelegations(&auth.DelegationSnapshot{
			Complete:      true,
			Members:       []auth.DelegatedMember{{Org: delegated733Org, User: delegated733User, Workspace: "-"}},
			RevokedGrants: []string{grantID},
		}, time.Now())
		w := clusterRetryKeyed(rig.b, body, "resume-cluster-revoked", grant, fields)
		if w.Code != http.StatusUnauthorized || !strings.Contains(w.Body.String(), "service_envelope_rejected") {
			t.Fatalf("revoked retry: %d %s", w.Code, w.Body.String())
		}
		if got := rig.upB.count.Load(); got != 0 {
			t.Fatalf("revoked retry dispatched %d items", got)
		}
		rig.upA.releaseAll()
	})
}

func TestClusterKeyedRetryReturnsCancelledBatch(t *testing.T) {
	rig := newClusterBatchRig(t)
	const key = "resume-cluster-cancelled"
	id, grant, fields := clusterSubmitKeyedGrant(t, rig.a, running733Body, key)
	rig.upA.awaitArrival(t, "the first item")
	w := asOrg733(rig.a, http.MethodPost, cancelPath733(id), "", "", delegated733Org, delegated733User)
	if w.Code != http.StatusOK {
		t.Fatalf("cancel: %d %s", w.Code, w.Body.String())
	}
	awaitClusterStatus(t, rig.b, id, "cancelled")
	w = clusterRetryKeyed(rig.b, running733Body, key, grant, fields)
	if got := acceptedKeyedBatch(t, w, "cancelled"); got != id {
		t.Fatalf("cancelled retry id %s, want %s", got, id)
	}
	if ranA, ranB := rig.upA.count.Load(), rig.upB.count.Load(); ranA != 1 || ranB != 0 {
		t.Fatalf("the owner ran %d items and the retry replica %d, want 1 and 0", ranA, ranB)
	}
}
