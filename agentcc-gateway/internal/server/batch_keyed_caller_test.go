package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// A batch submitted with an Idempotency-Key takes the keyed submit path. Its
// items run as the submitter, as an unkeyed batch's do, with auth on and off:
// each item calls the upstream with the org's own provider key, and its
// request-log entry names the submitter's key and org.
func TestKeyedBatchItemsRunAsTheSubmitter(t *testing.T) {
	for _, authEnabled := range []bool{true, false} {
		t.Run(fmt.Sprintf("auth=%v", authEnabled), func(t *testing.T) {
			rig := newR7BatchRig(t, authEnabled, false)
			req := httptest.NewRequest(http.MethodPost, "/-/batches", strings.NewReader(r7BatchBody))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(batchIdempotencyKeyHeader, "keyed-caller-"+fmt.Sprint(authEnabled))
			prepareBatch733(t, rig.srv)
			keyID := signBatch733(rig.srv, req, r7BatchBody)
			w := httptest.NewRecorder()
			rig.srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusAccepted {
				t.Fatalf("keyed submit: status %d body %s", w.Code, w.Body.String())
			}
			var sub map[string]any
			if err := json.Unmarshal(w.Body.Bytes(), &sub); err != nil {
				t.Fatal(err)
			}
			if sub["org_id"] != r7BatchOrgA || sub["key_id"] != keyID {
				t.Fatalf("submit org_id %v key_id %v; want %s and %s", sub["org_id"], sub["key_id"], r7BatchOrgA, keyID)
			}
			id, _ := sub["batch_id"].(string)

			got := rig.waitBatch(t, id, r7BatchOrgA)
			results, _ := got["results"].([]any)
			if len(results) != 2 {
				t.Fatalf("results %v; want 2", got["results"])
			}
			for _, r := range results {
				if item, _ := r.(map[string]any); item["status"] != "success" {
					t.Errorf("item %v did not succeed", item)
				}
			}

			calls := rig.up.seen()
			if len(calls) != 2 {
				t.Fatalf("the upstream got %d chat calls for 2 items", len(calls))
			}
			for _, c := range calls {
				if c != "Bearer "+r7BatchOrgAUpKey {
					t.Errorf("an item called the upstream with %q; want org A's own provider key", c)
				}
			}
			entries := rig.log.waitFor(2)
			if len(entries) != 2 {
				t.Fatalf("the request log holds %d entries for 2 items", len(entries))
			}
			for _, e := range entries {
				if e.AuthKeyID != keyID || e.Metadata["org_id"] != r7BatchOrgA {
					t.Errorf("log entry %s: auth_key_id %q org_id %q; want %s and %s", e.RequestID, e.AuthKeyID, e.Metadata["org_id"], keyID, r7BatchOrgA)
				}
			}
		})
	}
}
