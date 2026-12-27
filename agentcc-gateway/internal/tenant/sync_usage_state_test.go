package tenant

import (
	"context"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"
)

// The mark goes on once for each load that worked, from its first page, and
// empty from a control plane that does not send it.
func TestEachLoadHandsOnTheMarkOfTheUsagePauses(t *testing.T) {
	mark, fail := "a", false
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if fail {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		if mark != "" {
			w.Header().Set(usageStateHeader, mark)
		}
		if r.URL.Query().Get("after_id") == "" {
			_, _ = w.Write([]byte(`{"status":true,"result":{},"unbuilt_org_ids":[],"next_after_id":"b"}`))
			return
		}
		_, _ = w.Write([]byte(`{"status":true,"result":{},"unbuilt_org_ids":[]}`))
	}))
	defer server.Close()

	store := NewStore()
	var got []string
	store.OnUsageState(func(_ context.Context, mark string) { got = append(got, mark) })
	load := func(wantErr bool) {
		t.Helper()
		if err := SyncFromControlPlane(context.Background(), server.URL, "admin", store); (err != nil) != wantErr {
			t.Fatalf("load: %v", err)
		}
	}
	load(false)
	fail = true
	load(true)
	fail, mark = false, ""
	load(false)
	if want := []string{"a", ""}; !slices.Equal(got, want) {
		t.Fatalf("marks = %q, want %q", got, want)
	}
}
