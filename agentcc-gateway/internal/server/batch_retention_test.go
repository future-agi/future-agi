package server

import (
	"encoding/json"
	"net/http"
	"testing"
	"time"
)

// A caller reads on the batch and in the listing until when the results are
// there.
func TestCallerReadsUntilWhenABatchIsKept(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, ks, _ := newCallerAPITestServer(t, up.URL)
	key, raw := ks.Create("orgA-retention", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	key.KeyType = "internal"
	code, id := callerIdemSubmit(t, srv, raw, callerIdemBody, "")
	if code != http.StatusAccepted {
		t.Fatalf("submit = %d", code)
	}
	callerIdemAwait(t, srv, raw, id, func(s string) bool { return s == "completed" })

	type batchTimes struct {
		CompletedAt time.Time `json:"completed_at"`
		ExpiresAt   time.Time `json:"expires_at"`
	}
	read := func(method, path string, into any) {
		t.Helper()
		w := callerAPIReq(t, srv, method, path, raw, nil)
		if err := json.Unmarshal(w.Body.Bytes(), into); w.Code != http.StatusOK || err != nil {
			t.Fatalf("%s %s = %d, %v: %s", method, path, w.Code, err, w.Body)
		}
	}
	var one batchTimes
	var list struct {
		Data []batchTimes `json:"data"`
	}
	read(http.MethodGet, "/v1/batches/"+id, &one)
	read(http.MethodGet, "/v1/batches", &list)
	if one.ExpiresAt.Sub(one.CompletedAt) != time.Hour { // in memory, no setting
		t.Fatalf("completed %s, expires %s; want an hour later", one.CompletedAt, one.ExpiresAt)
	}
	if len(list.Data) != 1 || !list.Data[0].ExpiresAt.Equal(one.ExpiresAt) {
		t.Fatalf("the listing says %+v, want %s", list.Data, one.ExpiresAt)
	}
}
