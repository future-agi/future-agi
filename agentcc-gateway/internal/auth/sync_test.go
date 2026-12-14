package auth

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// A restarted gateway pointed at the control plane gets every active key back
// under the ID Django stores it by, next to its config.yaml keys.
func TestSyncKeysFromControlPlane_RestoresKeysAfterRestart(t *testing.T) {
	var gotAuth string
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/api-keys/bulk/" {
			http.NotFound(w, r)
			return
		}
		gotAuth = r.Header.Get("Authorization")
		json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{
				{"id": "key_2", "name": "ui-key", "key_hash": HashKey("sk-agentcc-ui-key"), "key_prefix": "sk-agentcc-u...",
					"metadata": map[string]string{"org_id": "org-1"}},
				{"id": "key_5c0ffee", "name": "newer", "key_hash": HashKey("sk-agentcc-newer")},
			},
		})
	}))
	defer controlPlane.Close()

	// Fresh process: only the env-seeded internal key, which takes cfg_1.
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "internal-backend", Key: "sk-agentcc-internal", KeyType: "internal"}))

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "shared-admin-token", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if gotAuth != "Bearer shared-admin-token" {
		t.Errorf("Authorization = %q, want the control-plane token", gotAuth)
	}
	if k := ks.Authenticate("sk-agentcc-ui-key"); k == nil || k.ID != "key_2" || k.Metadata["org_id"] != "org-1" {
		t.Fatalf("UI key after restart = %+v, want key_2 for org-1", k)
	}
	if k := ks.Authenticate("sk-agentcc-newer"); k == nil || k.ID != "key_5c0ffee" {
		t.Fatalf("second key after restart = %+v", k)
	}
	if k := ks.Authenticate("sk-agentcc-internal"); k == nil || k.ID != "cfg_1" {
		t.Fatalf("internal key after sync = %+v, want untouched cfg_1", k)
	}
}

// A pulled key goes through the checks a pushed one does: one without an ID, a
// hex SHA-256 key_hash or a readable expires_at is left out, and so is one
// whose fields do not decode; the rest of the set still loads. A field the
// gateway does not know is ignored, so a newer control plane cannot empty an
// older gateway's store.
func TestSyncKeysFromControlPlane_LeavesOutMalformedKeys(t *testing.T) {
	for name, malformed := range map[string]map[string]any{
		"missing id":     {"name": "no-id", "key_hash": HashKey("sk-agentcc-no-id")},
		"raw key":        {"id": "key_raw", "key_hash": "sk-agentcc-not-a-hash"},
		"bad expires_at": {"id": "key_expiry", "key_hash": HashKey("sk-agentcc-expiry"), "expires_at": "next week"},
		"numeric name":   {"id": "key_num", "key_hash": HashKey("sk-agentcc-num"), "name": 7},
	} {
		t.Run(name, func(t *testing.T) {
			controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(map[string]any{
					"status": true,
					"result": []map[string]any{
						{"id": "key_ok", "key_hash": HashKey("sk-agentcc-ok"), "added_later": "x"},
						malformed,
					},
				})
			}))
			defer controlPlane.Close()
			ks := NewKeyStore(authCfg())

			if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
				t.Fatalf("SyncKeysFromControlPlane: %v", err)
			}

			if k := ks.Authenticate("sk-agentcc-ok"); k == nil || k.ID != "key_ok" {
				t.Fatalf("well-formed key = %+v, want key_ok loaded", k)
			}
			if n := ks.Count(); n != 1 {
				t.Errorf("Count() = %d, want only the well-formed key", n)
			}
		})
	}
}

// keyEntry is one key as the control plane sends it.
func keyEntry(id, raw string) map[string]any {
	return map[string]any{"id": id, "key_hash": HashKey(raw)}
}

// pagedControlPlane serves pages in order: the first for a request with no
// cursor, then page i for cursor "page-i", with next_cursor naming the next
// page on every page but the last. The func it returns gives the query of each
// request so far.
func pagedControlPlane(t *testing.T, pages ...[]map[string]any) (*httptest.Server, func() []url.Values) {
	t.Helper()
	return slowPagedControlPlane(t, 0, pages...)
}

// slowPagedControlPlane is pagedControlPlane, answering each request only
// after delay.
func slowPagedControlPlane(t *testing.T, delay time.Duration, pages ...[]map[string]any) (*httptest.Server, func() []url.Values) {
	t.Helper()
	var mu sync.Mutex
	var queries []url.Values
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		queries = append(queries, r.URL.Query())
		mu.Unlock()
		time.Sleep(delay)
		i := 0
		if c := r.URL.Query().Get("after_id"); c != "" {
			n, err := strconv.Atoi(strings.TrimPrefix(c, "page-"))
			if err != nil || n < 1 || n >= len(pages) {
				http.NotFound(w, r)
				return
			}
			i = n
		}
		body := map[string]any{"status": true, "result": pages[i]}
		if i+1 < len(pages) {
			body["next_after_id"] = fmt.Sprintf("page-%d", i+1)
		}
		json.NewEncoder(w).Encode(body)
	}))
	t.Cleanup(srv.Close)
	return srv, func() []url.Values {
		mu.Lock()
		defer mu.Unlock()
		return append([]url.Values(nil), queries...)
	}
}

// A key set larger than one page comes a page at a time, each asked for with
// the page size and the cursor the previous page named, and every key loads.
func TestSyncKeysFromControlPlane_FollowsPages(t *testing.T) {
	controlPlane, requests := pagedControlPlane(t,
		[]map[string]any{keyEntry("key_a", "sk-agentcc-a"), keyEntry("key_b", "sk-agentcc-b")},
		[]map[string]any{keyEntry("key_c", "sk-agentcc-c")},
		[]map[string]any{keyEntry("key_d", "sk-agentcc-d")},
	)
	ks := NewKeyStore(authCfg())

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	for _, raw := range []string{"sk-agentcc-a", "sk-agentcc-b", "sk-agentcc-c", "sk-agentcc-d"} {
		if ks.Authenticate(raw) == nil {
			t.Errorf("%s not loaded", raw)
		}
	}
	got := requests()
	if len(got) != 3 {
		t.Fatalf("requests = %d, want one per page (3)", len(got))
	}
	wantCursors := []string{"", "page-1", "page-2"}
	for i, q := range got {
		if q.Get("limit") != strconv.Itoa(keySyncPageLimit) {
			t.Errorf("request %d limit = %q, want %d", i, q.Get("limit"), keySyncPageLimit)
		}
		if q.Get("after_id") != wantCursors[i] {
			t.Errorf("request %d after_id = %q, want %q", i, q.Get("after_id"), wantCursors[i])
		}
	}
}

// A control plane that predates paging ignores the page parameters and sends
// every key with no next_cursor: one request loads the whole set.
func TestSyncKeysFromControlPlane_OlderControlPlaneSendsOnePage(t *testing.T) {
	var requests atomic.Int32
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{keyEntry("key_a", "sk-agentcc-a"), keyEntry("key_b", "sk-agentcc-b")},
		})
	}))
	defer controlPlane.Close()
	ks := NewKeyStore(authCfg())

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if n := requests.Load(); n != 1 {
		t.Errorf("requests = %d, want 1", n)
	}
	if n := ks.Count(); n != 2 {
		t.Errorf("Count() = %d, want both keys", n)
	}
}

// No key loads while pages are still being read: the set loads as one once
// the last page has arrived.
func TestSyncKeysFromControlPlane_LoadsOnceTheLastPageArrives(t *testing.T) {
	ks := NewKeyStore(authCfg())
	var loadedEarly atomic.Bool
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("after_id") == "" {
			json.NewEncoder(w).Encode(map[string]any{
				"status":      true,
				"result":      []map[string]any{keyEntry("key_a", "sk-agentcc-a")},
				"next_after_id": "page-1",
			})
			return
		}
		if ks.Lookup("sk-agentcc-a") != nil {
			loadedEarly.Store(true)
		}
		json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{keyEntry("key_b", "sk-agentcc-b")},
		})
	}))
	defer controlPlane.Close()

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if loadedEarly.Load() {
		t.Error("a key from the first page loaded before the last page arrived")
	}
	if ks.Authenticate("sk-agentcc-a") == nil || ks.Authenticate("sk-agentcc-b") == nil {
		t.Error("the keys of both pages did not load")
	}
}

// A sync that fails on a later page loads nothing from the pages before it:
// the keys of the last complete sync stay, and a key only the failed sync
// carried is not loaded.
func TestSyncKeysFromControlPlane_IncompleteSetKeepsLastSyncedKeys(t *testing.T) {
	for name, failPage := range map[string]func(w http.ResponseWriter){
		"error status": func(w http.ResponseWriter) {
			w.WriteHeader(http.StatusInternalServerError)
		},
		"truncated body": func(w http.ResponseWriter) {
			io.WriteString(w, `{"status": true, "result": [{"id": "key_cut"`)
		},
		"status false": func(w http.ResponseWriter) {
			json.NewEncoder(w).Encode(map[string]any{"status": false, "result": []any{}})
		},
	} {
		t.Run(name, func(t *testing.T) {
			var paged atomic.Bool
			controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch {
				case !paged.Load():
					json.NewEncoder(w).Encode(map[string]any{
						"status": true,
						"result": []map[string]any{keyEntry("key_old", "sk-agentcc-old")},
					})
				case r.URL.Query().Get("after_id") == "":
					json.NewEncoder(w).Encode(map[string]any{
						"status":      true,
						"result":      []map[string]any{keyEntry("key_new", "sk-agentcc-new")},
						"next_after_id": "page-1",
					})
				default:
					failPage(w)
				}
			}))
			defer controlPlane.Close()
			ks := NewKeyStore(authCfg())
			if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
				t.Fatalf("first sync: %v", err)
			}

			paged.Store(true)
			if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err == nil {
				t.Fatal("sync whose second page failed returned nil, want an error")
			}

			if k := ks.Authenticate("sk-agentcc-old"); k == nil || k.ID != "key_old" {
				t.Errorf("key from the last complete sync = %+v, want key_old kept", k)
			}
			if k := ks.Authenticate("sk-agentcc-new"); k != nil {
				t.Errorf("key from the failed sync's first page = %+v, want it not loaded", k)
			}
		})
	}
}

// A key over the size limit is left out, and the rest of the set loads.
func TestSyncKeysFromControlPlane_LeavesOutOversizedKey(t *testing.T) {
	big := keyEntry("key_big", "sk-agentcc-big")
	big["name"] = strings.Repeat("n", syncedKeyMaxBytes)
	controlPlane, _ := pagedControlPlane(t, []map[string]any{keyEntry("key_ok", "sk-agentcc-ok"), big})
	ks := NewKeyStore(authCfg())

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if k := ks.Authenticate("sk-agentcc-ok"); k == nil || k.ID != "key_ok" {
		t.Fatalf("key within the limit = %+v, want key_ok loaded", k)
	}
	if k := ks.Authenticate("sk-agentcc-big"); k != nil {
		t.Errorf("key over the limit = %+v, want it left out", k)
	}
}

// A control plane that names the same cursor again fails the sync instead of
// looping, and nothing from it loads.
func TestSyncKeysFromControlPlane_FailsWhenCursorRepeats(t *testing.T) {
	var requests atomic.Int32
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		json.NewEncoder(w).Encode(map[string]any{
			"status":      true,
			"result":      []map[string]any{keyEntry("key_loop", "sk-agentcc-loop")},
			"next_after_id": "same",
		})
	}))
	defer controlPlane.Close()
	ks := NewKeyStore(authCfg())

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err == nil {
		t.Fatal("SyncKeysFromControlPlane returned nil, want an error for a repeated cursor")
	}

	if n := requests.Load(); n != 2 {
		t.Errorf("requests = %d, want 2 (the repeat shows on the second page)", n)
	}
	if k := ks.Authenticate("sk-agentcc-loop"); k != nil {
		t.Errorf("key from a failed sync = %+v, want it not loaded", k)
	}
}

// A walk that never reaches a last page fails once it has read keySyncMaxPages.
func TestSyncKeysFromControlPlane_FailsPastThePageLimit(t *testing.T) {
	saved := keySyncMaxPages
	keySyncMaxPages = 3
	t.Cleanup(func() { keySyncMaxPages = saved })

	var requests atomic.Int32
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := requests.Add(1)
		json.NewEncoder(w).Encode(map[string]any{
			"status":      true,
			"result":      []any{},
			"next_after_id": fmt.Sprintf("page-%d", n),
		})
	}))
	defer controlPlane.Close()

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", NewKeyStore(authCfg())); err == nil {
		t.Fatal("SyncKeysFromControlPlane returned nil, want an error past the page limit")
	}

	if n := requests.Load(); n != 3 {
		t.Errorf("requests = %d, want 3", n)
	}
}

// A key set over keySyncMaxBytes across its pages fails the sync, and nothing
// from it loads.
func TestSyncKeysFromControlPlane_FailsPastTheSetSizeLimit(t *testing.T) {
	// One key below is 92 bytes: the first page fits, the second does not.
	saved := keySyncMaxBytes
	keySyncMaxBytes = 150
	t.Cleanup(func() { keySyncMaxBytes = saved })

	controlPlane, _ := pagedControlPlane(t,
		[]map[string]any{keyEntry("key_a", "sk-agentcc-a")},
		[]map[string]any{keyEntry("key_b", "sk-agentcc-b")},
	)
	ks := NewKeyStore(authCfg())

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err == nil {
		t.Fatal("SyncKeysFromControlPlane returned nil, want an error past the set size limit")
	}

	if n := ks.Count(); n != 0 {
		t.Errorf("Count() = %d, want nothing loaded from a failed sync", n)
	}
}

// shortenKeySyncTimeouts runs the key sync with test-sized time limits.
func shortenKeySyncTimeouts(t *testing.T, page, walk time.Duration) {
	t.Helper()
	savedPage, savedWalk := keySyncPageTimeout, keySyncTimeout
	keySyncPageTimeout, keySyncTimeout = page, walk
	t.Cleanup(func() { keySyncPageTimeout, keySyncTimeout = savedPage, savedWalk })
}

// fivePages is a key set of five one-key pages, key_0 to key_4.
func fivePages() [][]map[string]any {
	pages := make([][]map[string]any, 5)
	for i := range pages {
		pages[i] = []map[string]any{keyEntry(fmt.Sprintf("key_%d", i), fmt.Sprintf("sk-agentcc-%d", i))}
	}
	return pages
}

// The page time limit is per page: a walk whose every page arrives within it
// loads, however much longer than one page's limit the whole walk takes.
func TestSyncKeysFromControlPlane_EachPageHasItsOwnTimeout(t *testing.T) {
	shortenKeySyncTimeouts(t, 500*time.Millisecond, time.Minute)
	pages := fivePages()
	controlPlane, requests := slowPagedControlPlane(t, 150*time.Millisecond, pages...)
	ks := NewKeyStore(authCfg())

	start := time.Now()
	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
	elapsed := time.Since(start)

	// Five pages of at least 150ms each outlast one page's limit, so a limit
	// spent across the whole walk would have failed it.
	if elapsed <= keySyncPageTimeout {
		t.Fatalf("walk took %s, want longer than one page's limit (%s) for the test to be meaningful", elapsed, keySyncPageTimeout)
	}
	if n := len(requests()); n != len(pages) {
		t.Errorf("requests = %d, want one per page (%d)", n, len(pages))
	}
	if n := ks.Count(); n != len(pages) {
		t.Errorf("Count() = %d, want every key (%d)", n, len(pages))
	}
}

// A walk that has not reached its last page within keySyncTimeout fails, though
// each page arrives within its own limit, and nothing from it loads.
func TestSyncKeysFromControlPlane_FailsPastTheWalkTimeout(t *testing.T) {
	shortenKeySyncTimeouts(t, time.Minute, 300*time.Millisecond)
	pages := fivePages()
	controlPlane, requests := slowPagedControlPlane(t, 150*time.Millisecond, pages...)
	ks := NewKeyStore(authCfg())

	err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks)
	if err == nil {
		t.Fatal("SyncKeysFromControlPlane returned nil, want an error past the walk's time limit")
	}
	if !strings.Contains(err.Error(), "did not send its last page") {
		t.Errorf("error = %q, want it to say the walk ran out of time", err)
	}
	if n := len(requests()); n >= len(pages) {
		t.Errorf("requests = %d, want the walk to end before its last page (%d)", n, len(pages))
	}
	if n := ks.Count(); n != 0 {
		t.Errorf("Count() = %d, want nothing loaded from a failed sync", n)
	}
}

// ---------- Versioned walks ----------

// versionedEntry is a key as the control plane serves it at version v, with
// the models it allows, if any.
func versionedEntry(id, raw string, v int64, models ...string) map[string]any {
	row := keyEntry(id, raw)
	row["sync_version"] = v
	if models != nil {
		row["models"] = models
	}
	return row
}

// keyRow is a key as a control plane that predates versions serves it, with
// the models it allows.
func keyRow(id, raw string, models ...string) map[string]any {
	row := keyEntry(id, raw)
	row["models"] = models
	return row
}

// flaggedControlPlane serves pages as pagedControlPlane does, with
// "versioned": flags[i] on page i; a nil flag leaves the field out, as a
// control plane that predates versions does.
func flaggedControlPlane(t *testing.T, flags []any, pages ...[]map[string]any) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		i := 0
		if c := r.URL.Query().Get("after_id"); c != "" {
			n, err := strconv.Atoi(strings.TrimPrefix(c, "page-"))
			if err != nil || n < 1 || n >= len(pages) {
				http.NotFound(w, r)
				return
			}
			i = n
		}
		body := map[string]any{"status": true, "result": pages[i]}
		if flags[i] != nil {
			body["versioned"] = flags[i]
		}
		if i+1 < len(pages) {
			body["next_after_id"] = fmt.Sprintf("page-%d", i+1)
		}
		json.NewEncoder(w).Encode(body)
	}))
	t.Cleanup(srv.Close)
	return srv
}

// seededKeyStore holds one config.yaml key and two keys an earlier sync loaded
// (key_a, key_b).
func seededKeyStore(t *testing.T) *KeyStore {
	t.Helper()
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config"}))
	if n := ks.SyncFromHashes([]SyncedKey{
		{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")},
		{ID: "key_b", Name: "synced-b", KeyHash: HashKey("sk-agentcc-synced-b")},
	}); n != 2 {
		t.Fatalf("seed: loaded %d synced keys, want 2", n)
	}
	return ks
}

// assertConfigKeyKept checks the seeded config.yaml key is in both indexes.
// It is found by hash, not by an assumed ID.
func assertConfigKeyKept(t *testing.T, ks *KeyStore) {
	t.Helper()
	k := ks.Authenticate("sk-agentcc-config")
	if k == nil || k.Source != "config" || k.Name != "config-key" {
		t.Fatalf("config key = %+v, want it untouched", k)
	}
	if got := ks.Get(k.ID); got != k {
		t.Errorf("Get(%q) = %+v, want the config key", k.ID, got)
	}
}

// assertSeededKeysKept checks both indexes still hold every seeded key.
func assertSeededKeysKept(t *testing.T, ks *KeyStore) {
	t.Helper()
	assertConfigKeyKept(t, ks)
	for raw, id := range map[string]string{
		"sk-agentcc-synced-a": "key_a",
		"sk-agentcc-synced-b": "key_b",
	} {
		if k := ks.Authenticate(raw); k == nil || k.ID != id {
			t.Errorf("Authenticate for %s = %+v, want the key kept", id, k)
		}
		if k := ks.Get(id); k == nil {
			t.Errorf("Get(%q) = nil, want the key kept", id)
		}
	}
	if n := ks.Count(); n != 3 {
		t.Errorf("Count() = %d, want 3", n)
	}
}

// keySyncServer answers the bulk key endpoint with a fixed status and body.
func keySyncServer(t *testing.T, code int, body string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/api-keys/bulk/" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		io.WriteString(w, body)
	}))
	t.Cleanup(srv.Close)
	return srv
}

// versionedControlPlane serves pages as pagedControlPlane does, every page
// saying its rows are versioned.
func versionedControlPlane(t *testing.T, pages ...[]map[string]any) *httptest.Server {
	t.Helper()
	flags := make([]any, len(pages))
	for i := range flags {
		flags[i] = true
	}
	return flaggedControlPlane(t, flags, pages...)
}

// The walk reads each key's sync_version, and a row loads only at the
// version the store keeps or above: a page that serves an older row than the
// one the last walk loaded leaves the key as it is, the row at the same
// version loads (with an expires_at the notice could not carry), and a newer
// one replaces it.
func TestSyncKeysFromControlPlane_LoadsAtOrAboveTheVersionKept(t *testing.T) {
	const raw = "sk-agentcc-versions"
	ks := NewKeyStore(authCfg())
	later := time.Now().Add(time.Hour).UTC().Truncate(time.Second)
	equal := versionedEntry("key_k", raw, 3, "gpt-4o-mini")
	equal["expires_at"] = later.Format(time.RFC3339)

	for _, step := range []struct {
		row     map[string]any
		want    []string
		expires *time.Time
	}{
		{versionedEntry("key_k", raw, 3, "gpt-4o-mini"), []string{"gpt-4o-mini"}, nil},
		{versionedEntry("key_k", raw, 2, "gpt-4o", "o1"), []string{"gpt-4o-mini"}, nil},
		{equal, []string{"gpt-4o-mini"}, &later},
		{versionedEntry("key_k", raw, 4, "gpt-4o"), []string{"gpt-4o"}, nil},
	} {
		controlPlane := versionedControlPlane(t, []map[string]any{step.row})
		if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
			t.Fatalf("SyncKeysFromControlPlane: %v", err)
		}
		k := ks.Authenticate(raw)
		if k == nil || !slices.Equal(k.AllowedModels, step.want) {
			t.Fatalf("after a page serving version %v, key = %+v, want models %v",
				step.row["sync_version"], k, step.want)
		}
		if step.expires != nil && (k.ExpiresAt == nil || !k.ExpiresAt.Equal(*step.expires)) {
			t.Errorf("after the row at the version kept, ExpiresAt = %v, want %v", k.ExpiresAt, *step.expires)
		}
	}
}

// walkControlPlane serves the key set a page at a time, each page built from
// the rows it has as the page is served, as the real one reads its database.
// pages lists the key IDs of each page, served in order as pagedControlPlane
// serves its pages. onPage runs as page i (from 0) is served, before the
// answer is built: a notice it applies to the store lands after the walk
// began and before it loads, as one that reaches the gateway while the walk
// reads its pages does. versioned puts "versioned": true on every page.
type walkControlPlane struct {
	pages     [][]string
	onPage    func(i int)
	versioned bool

	mu   sync.Mutex
	rows map[string]map[string]any
}

// start serves cp until the test ends and returns its URL.
func (cp *walkControlPlane) start(t *testing.T) string {
	t.Helper()
	srv := httptest.NewServer(cp)
	t.Cleanup(srv.Close)
	return srv.URL
}

func (cp *walkControlPlane) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	i := 0
	if c := r.URL.Query().Get("after_id"); c != "" {
		n, err := strconv.Atoi(strings.TrimPrefix(c, "page-"))
		if err != nil || n < 1 || n >= len(cp.pages) {
			http.NotFound(w, r)
			return
		}
		i = n
	}
	if cp.onPage != nil {
		cp.onPage(i)
	}
	body := map[string]any{"status": true, "result": cp.rowsOf(cp.pages[i])}
	if cp.versioned {
		body["versioned"] = true
	}
	if i+1 < len(cp.pages) {
		body["next_after_id"] = fmt.Sprintf("page-%d", i+1)
	}
	json.NewEncoder(w).Encode(body)
}

// rowsOf gives the rows kept for ids, in order, leaving out an ID with none.
func (cp *walkControlPlane) rowsOf(ids []string) []map[string]any {
	cp.mu.Lock()
	defer cp.mu.Unlock()
	rows := []map[string]any{}
	for _, id := range ids {
		if row, ok := cp.rows[id]; ok {
			rows = append(rows, row)
		}
	}
	return rows
}

// setRow makes row the control plane's row for id. nil removes it, as when
// the key is revoked or deleted.
func (cp *walkControlPlane) setRow(id string, row map[string]any) {
	cp.mu.Lock()
	defer cp.mu.Unlock()
	if row == nil {
		delete(cp.rows, id)
		return
	}
	cp.rows[id] = row
}

// B1, as a walk meets it: an update is in flight when a revoke lands. The walk
// reads the key active at the update's version (2); the revoke commits after
// the update, at version 3, and its notice reaches this gateway while the walk
// reads its next page. The key ends revoked. The update's own notice,
// arriving late, changes nothing, and the next walk, which no longer serves
// the key, drops it.
func TestSyncKeysFromControlPlane_B1_RevokeDuringTheWalkOutlastsTheOlderPage(t *testing.T) {
	const raw = "sk-agentcc-b1-walk"
	ks := NewKeyStore(authCfg())
	loadVersioned(ks, SyncedKey{ID: "key_k", KeyHash: HashKey(raw), Version: 1, Models: []string{"gpt-4o", "o1"}})
	cp := &walkControlPlane{
		pages:     [][]string{{"key_k"}, {"key_c"}},
		versioned: true,
		rows: map[string]map[string]any{
			"key_k": versionedEntry("key_k", raw, 2, "gpt-4o"),
			"key_c": versionedEntry("key_c", "sk-agentcc-c", 1),
		},
	}
	var revoked atomic.Bool
	cp.onPage = func(i int) {
		if i != 1 || !revoked.CompareAndSwap(false, true) {
			return
		}
		cp.setRow("key_k", nil)
		if !ks.RevokeVersioned("key_k", 3) {
			t.Error("RevokeVersioned(key_k, 3) = false, want the revoke taken")
		}
	}
	controlPlane := cp.start(t)

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if k := ks.Authenticate(raw); k != nil {
		t.Fatalf("key revoked during the walk authenticated as %+v", k)
	}
	if k := ks.Get("key_k"); k == nil || k.Status != "revoked" {
		t.Errorf("key_k = %+v, want it kept, revoked, until a walk that began after the revoke", k)
	}
	if _, ok := ks.UpdateVersioned("key_k", 2, nil, nil, []string{"gpt-4o"}, nil, nil); !ok {
		t.Error("UpdateVersioned(key_k, 2) found no key")
	}
	if k := ks.Authenticate(raw); k != nil {
		t.Fatalf("key authenticated as %+v after the update's late notice", k)
	}
	if ks.Authenticate("sk-agentcc-c") == nil {
		t.Error("the key on the second page did not load")
	}

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
		t.Fatalf("next sync: %v", err)
	}
	if k := ks.Lookup(raw); k != nil {
		t.Errorf("key_k = %+v after a walk that no longer serves it, want it dropped", k)
	}
}

// R3, as a walk meets it: an update notice reaches this gateway while the walk
// reads its next page, after the page that served the key's older row. The
// notice's version stands once the walk loads, every field of it. The next
// walk serves the row at the notice's version, which carries the notice's
// fields (equal versions, equal content), and the key keeps them.
func TestSyncKeysFromControlPlane_R3_UpdateDuringTheWalkOutlastsTheOlderPage(t *testing.T) {
	const raw = "sk-agentcc-r3-walk"
	ks := NewKeyStore(authCfg())
	loadVersioned(ks, SyncedKey{ID: "key_k", Name: "k", KeyHash: HashKey(raw), Version: 1, Models: []string{"gpt-4o", "gpt-4o-mini"}})
	cp := &walkControlPlane{
		pages:     [][]string{{"key_k"}, {"key_c"}},
		versioned: true,
		rows: map[string]map[string]any{
			"key_k": versionedEntry("key_k", raw, 1, "gpt-4o", "gpt-4o-mini"),
			"key_c": versionedEntry("key_c", "sk-agentcc-c", 1),
		},
	}
	name, owner := "k-narrowed", ""
	metadata := map[string]string{"org_id": "org-1"}
	var updated atomic.Bool
	cp.onPage = func(i int) {
		if i != 1 || !updated.CompareAndSwap(false, true) {
			return
		}
		row := versionedEntry("key_k", raw, 2, "gpt-4o-mini")
		row["name"] = name
		row["owner"] = owner
		row["providers"] = []string{}
		row["metadata"] = metadata
		cp.setRow("key_k", row)
		models, providers := []string{"gpt-4o-mini"}, []string{}
		if _, ok := ks.UpdateVersioned("key_k", 2, &name, &owner, models, providers, metadata); !ok {
			t.Error("UpdateVersioned(key_k, 2) found no key")
		}
	}
	controlPlane := cp.start(t)

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	narrowed := func(k *APIKey) bool {
		return k != nil && k.Name == name && slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) &&
			len(k.Metadata) == 1 && k.Metadata["org_id"] == "org-1"
	}
	if k := ks.Authenticate(raw); !narrowed(k) {
		t.Fatalf("key = %+v, want the notice's version 2, not the page's version 1", k)
	}

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
		t.Fatalf("next sync: %v", err)
	}
	if k := ks.Authenticate(raw); !narrowed(k) {
		t.Errorf("key_k = %+v after a walk serving the version kept, want the notice's fields", k)
	}
}

// A key created while a walk reads its pages, which the control plane stores
// too late for the page that would have had it, stays through that walk: the
// create's notice came after the walk began. A walk that began after the
// create and still leaves it out drops it.
func TestSyncKeysFromControlPlane_KeyCreatedDuringTheWalkStays(t *testing.T) {
	ks := NewKeyStore(authCfg())
	cp := &walkControlPlane{
		pages:     [][]string{{"key_a"}, {"key_b"}},
		versioned: true,
		rows: map[string]map[string]any{
			"key_a": versionedEntry("key_a", "sk-agentcc-a", 1),
			"key_b": versionedEntry("key_b", "sk-agentcc-b", 1),
		},
	}
	var created atomic.Bool
	createdKey := make(chan string, 1)
	cp.onPage = func(i int) {
		if i == 1 && created.CompareAndSwap(false, true) {
			_, raw := ks.CreateVersioned(1, "created", "", nil, nil, map[string]string{"org_id": "org-1"})
			createdKey <- raw
		}
	}
	controlPlane := cp.start(t)

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
	raw := <-createdKey
	if ks.Authenticate(raw) == nil {
		t.Fatal("key created during the walk was dropped by it")
	}
	if ks.Authenticate("sk-agentcc-a") == nil || ks.Authenticate("sk-agentcc-b") == nil {
		t.Error("the keys on the pages did not load")
	}

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
		t.Fatalf("next sync: %v", err)
	}
	if k := ks.Lookup(raw); k != nil {
		t.Errorf("created key = %+v after a walk that began after it and left it out, want it dropped", k)
	}
}

// The window paging opened, closed for a control plane that predates
// versions: while a legacy walk reads its pages, a revoke, a narrowing update
// and a create reach this gateway as unversioned notices. Once the walk
// loads, the revoke and the update stand and the created key is kept, though
// the first page was read before them.
func TestSyncKeysFromControlPlane_LegacyPagedWalkKeepsChangesAppliedDuringIt(t *testing.T) {
	ks := NewKeyStore(authCfg())
	ks.SyncFromHashes([]SyncedKey{
		{ID: "key_rev", KeyHash: HashKey("sk-agentcc-rev")},
		{ID: "key_k", KeyHash: HashKey("sk-agentcc-k"), Models: []string{"gpt-4o", "o1"}},
	})
	cp := &walkControlPlane{
		pages: [][]string{{"key_rev", "key_k"}, {"key_c"}},
		rows: map[string]map[string]any{
			"key_rev": keyEntry("key_rev", "sk-agentcc-rev"),
			"key_k":   keyRow("key_k", "sk-agentcc-k", "gpt-4o", "o1"),
			"key_c":   keyEntry("key_c", "sk-agentcc-c"),
		},
	}
	var changed atomic.Bool
	createdKey := make(chan string, 1)
	cp.onPage = func(i int) {
		if i != 1 || !changed.CompareAndSwap(false, true) {
			return
		}
		cp.setRow("key_rev", nil)
		if !ks.Revoke("key_rev") {
			t.Error("Revoke(key_rev) found no key")
		}
		cp.setRow("key_k", keyRow("key_k", "sk-agentcc-k", "gpt-4o-mini"))
		if _, ok := ks.Update("key_k", nil, nil, []string{"gpt-4o-mini"}, nil, nil); !ok {
			t.Error("Update(key_k) found no key")
		}
		_, raw := ks.Create("created", "", nil, nil, nil)
		createdKey <- raw
	}
	controlPlane := cp.start(t)

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
	created := <-createdKey

	if k := ks.Authenticate("sk-agentcc-rev"); k != nil {
		t.Errorf("key revoked during the walk authenticated as %+v", k)
	}
	if k := ks.Authenticate("sk-agentcc-k"); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
		t.Errorf("key_k = %+v, want the update's [gpt-4o-mini], not the first page's row", k)
	}
	if ks.Authenticate(created) == nil {
		t.Error("key created during the walk was dropped by it")
	}
	if ks.Authenticate("sk-agentcc-c") == nil {
		t.Error("the key on the second page did not load")
	}
}

// Two walks overlap, as the startup walk and the walk after a resubscribe can.
// The first reads the page that serves key_k; then the control plane revokes
// key_k, and its broadcast never reaches this replica. The second walk begins
// after the revoke, reads a set without key_k and loads first, dropping key_k
// if held. The first walk's set arrives last and does not load, so key_k stays
// out, held or not.
func TestSyncKeysFromControlPlane_EarlierWalkDoesNotLoadOverALaterOne(t *testing.T) {
	const raw = "sk-agentcc-overlapping-walks"
	for _, held := range []bool{true, false} {
		t.Run(fmt.Sprintf("held=%v", held), func(t *testing.T) {
			ks := NewKeyStore(authCfg())
			if held {
				loadVersioned(ks, SyncedKey{ID: "key_k", KeyHash: HashKey(raw), Version: 4})
			}
			cp := &walkControlPlane{
				pages:     [][]string{{"key_k"}, {"key_c"}},
				versioned: true,
				rows: map[string]map[string]any{
					"key_k": versionedEntry("key_k", raw, 4),
					"key_c": versionedEntry("key_c", "sk-agentcc-c", 1),
				},
			}
			reached := make(chan struct{})
			release := make(chan struct{})
			var first atomic.Bool
			cp.onPage = func(i int) {
				if i != 1 || !first.CompareAndSwap(false, true) {
					return
				}
				// The first walk has read key_k's page. The control plane
				// revokes key_k; no notice reaches this replica.
				cp.setRow("key_k", nil)
				close(reached)
				<-release
			}
			controlPlane := cp.start(t)
			// Registered after the server's Close, so it runs before it and
			// the first walk's page is answered even if the test fails early.
			var once sync.Once
			releaseFirst := func() { once.Do(func() { close(release) }) }
			t.Cleanup(releaseFirst)

			firstDone := make(chan error, 1)
			go func() {
				firstDone <- SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks)
			}()
			select {
			case <-reached:
			case err := <-firstDone:
				t.Fatalf("the first walk ended before its second page: %v", err)
			case <-time.After(10 * time.Second):
				t.Fatal("the first walk did not reach its second page")
			}

			if err := SyncKeysFromControlPlane(context.Background(), controlPlane, "", ks); err != nil {
				t.Fatalf("the second walk: %v", err)
			}
			if k := ks.Lookup(raw); k != nil {
				t.Fatalf("key_k = %+v after the second walk left it out, want it dropped", k)
			}

			releaseFirst()
			if err := <-firstDone; err != nil {
				t.Fatalf("the first walk: %v", err)
			}
			if k := ks.Authenticate(raw); k != nil {
				t.Errorf("key_k authenticated as %+v from the first walk's page, read before the revoke", k)
			}
			if ks.Authenticate("sk-agentcc-c") == nil {
				t.Error("key_c did not load")
			}
		})
	}
}

// A control plane that predates versions, as after a rollback, serves rows
// with no sync_version and no flag. Its walk loads as before versions
// existed and is authoritative for the keys it serves: a key a versioned
// notice revoked loads again when the walk serves it active.
func TestSyncKeysFromControlPlane_LegacyWalkIsAuthoritativeForTheKeysItServes(t *testing.T) {
	const raw = "sk-agentcc-rolled-back"
	ks := NewKeyStore(authCfg())
	loadVersioned(ks, SyncedKey{ID: "key_k", KeyHash: HashKey(raw), Version: 3, Models: []string{"o1"}})
	if !ks.RevokeVersioned("key_k", 4) {
		t.Fatal("RevokeVersioned(key_k, 4) = false, want the revoke taken")
	}
	controlPlane, _ := pagedControlPlane(t, []map[string]any{keyRow("key_k", raw, "gpt-4o")})

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o"}) {
		t.Fatalf("key = %+v, want the legacy walk's row loaded, active", k)
	}
}

// The flag, not the values of the rows, makes a walk versioned: a set whose
// every row is at version 1 is a versioned walk when its pages say so, so a
// key disabled at version 2 stays out of it, and the rows that load keep
// their version.
func TestWalkWithAllRowsAtVersionOneIsVersioned(t *testing.T) {
	const raw = "sk-agentcc-all-ones"
	ks := NewKeyStore(authCfg())
	loadVersioned(ks, SyncedKey{ID: "key_k", KeyHash: HashKey(raw), Version: 1})
	if !ks.RevokeVersioned("key_k", 2) {
		t.Fatal("RevokeVersioned(key_k, 2) = false, want the revoke taken")
	}
	controlPlane := versionedControlPlane(t, []map[string]any{
		versionedEntry("key_k", raw, 1),
		versionedEntry("key_b", "sk-agentcc-b", 1),
	})

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if k := ks.Authenticate(raw); k != nil {
		t.Errorf("key disabled at 2 authenticated as %+v after a versioned walk serving version 1", k)
	}
	if ks.Authenticate("sk-agentcc-b") == nil {
		t.Error("key_b did not load")
	}
	if kv, found := record(ks, "key_b"); !found || kv.version != 1 {
		t.Errorf("record of key_b = %+v (found %v), want version 1", kv, found)
	}
}

// A walk whose pages carry no flag is a legacy walk, whatever its rows carry:
// no sync_version is read, and the set loads as before versions existed. A
// key disabled at version 7 loads again when the set serves it active, even
// at version 5, and a row at version 0, which a versioned walk leaves out,
// loads.
func TestWalkWithoutFlagIsLegacy(t *testing.T) {
	const raw = "sk-agentcc-no-flag"
	ks := NewKeyStore(authCfg())
	loadVersioned(ks, SyncedKey{ID: "key_k", KeyHash: HashKey(raw), Version: 6})
	if !ks.RevokeVersioned("key_k", 7) {
		t.Fatal("RevokeVersioned(key_k, 7) = false, want the revoke taken")
	}
	controlPlane, _ := pagedControlPlane(t, []map[string]any{
		versionedEntry("key_k", raw, 5, "gpt-4o"),
		versionedEntry("key_zero", "sk-agentcc-zero", 0),
	})

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o"}) {
		t.Errorf("key_k = %+v, want the legacy row loaded, active", k)
	}
	if ks.Authenticate("sk-agentcc-zero") == nil {
		t.Error("a legacy walk left out the row at version 0")
	}
	if kv, found := record(ks, "key_k"); found {
		t.Errorf("record of key_k = %+v, want it forgotten by the legacy walk that serves the key", kv)
	}
}

// Pages that disagree on the flag, as from control planes of two releases
// during a rolling deploy, fail the walk, and nothing from it loads.
func TestWalkWithDisagreeingPageFlagsLoadsNothing(t *testing.T) {
	for name, flags := range map[string][]any{
		"versioned, then no flag": {true, nil},
		"no flag, then versioned": {nil, true},
		"versioned, then false":   {true, false},
	} {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(authCfg())
			ks.SyncFromHashes([]SyncedKey{{ID: "key_old", KeyHash: HashKey("sk-agentcc-old")}})
			controlPlane := flaggedControlPlane(t, flags,
				[]map[string]any{versionedEntry("key_a", "sk-agentcc-a", 1)},
				[]map[string]any{versionedEntry("key_b", "sk-agentcc-b", 1)},
			)

			err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks)
			if err == nil || !strings.Contains(err.Error(), "disagree") {
				t.Fatalf("SyncKeysFromControlPlane = %v, want an error for pages that disagree on the flag", err)
			}
			if ks.Authenticate("sk-agentcc-old") == nil {
				t.Error("the key of the last complete walk was dropped")
			}
			if ks.Lookup("sk-agentcc-a") != nil || ks.Lookup("sk-agentcc-b") != nil {
				t.Error("a key from the failed walk loaded")
			}
		})
	}
}

// A complete, empty key set means the control plane holds no keys: every
// synced key goes from both indexes and the config.yaml key stays.
func TestSyncKeysFromControlPlane_CompleteEmptySetRemovesSyncedKeys(t *testing.T) {
	ks := seededKeyStore(t)
	srv := keySyncServer(t, http.StatusOK, `{"status":true,"result":[],"complete":true}`)

	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	for raw, id := range map[string]string{"sk-agentcc-synced-a": "key_a", "sk-agentcc-synced-b": "key_b"} {
		if k := ks.Authenticate(raw); k != nil {
			t.Errorf("synced key %s still authenticates after a complete empty set", id)
		}
		if k := ks.Lookup(raw); k != nil {
			t.Errorf("synced key %s still in the hash index", id)
		}
		if k := ks.Get(id); k != nil {
			t.Errorf("synced key %s still in the ID index", id)
		}
	}
	assertConfigKeyKept(t, ks)
	if n := ks.Count(); n != 1 {
		t.Errorf("Count() = %d, want only the config key", n)
	}
}

// Anything that is not a complete key set leaves every key in place: no
// response, an error status, a body that does not decode, status false, a null
// or missing result, or a result whose every key is malformed.
func TestSyncKeysFromControlPlane_KeepsKeysWhenResponseIsNotAKeySet(t *testing.T) {
	malformedOnly := `[null,{"id":"key_raw","key_hash":"sk-agentcc-not-a-hash"},{"name":"no-id","key_hash":"` +
		HashKey("sk-agentcc-no-id") + `"}]`
	for name, tc := range map[string]struct {
		code    int
		body    string
		wantErr bool
	}{
		"server error":         {http.StatusInternalServerError, `{"status":false}`, true},
		"unavailable":          {http.StatusServiceUnavailable, ``, true},
		"ok with empty body":   {http.StatusOK, ``, true},
		"truncated body":       {http.StatusOK, `{"status":true,"result":[],"complete":tr`, true},
		"result not a list":    {http.StatusOK, `{"status":true,"result":{},"complete":true}`, true},
		"complete not a bool":  {http.StatusOK, `{"status":true,"result":[],"complete":"true"}`, true},
		"status false":         {http.StatusOK, `{"status":false,"result":[],"complete":true}`, true},
		"status missing":       {http.StatusOK, `{"result":[],"complete":true}`, true},
		"result null":          {http.StatusOK, `{"status":true,"result":null,"complete":true}`, false},
		"result missing":       {http.StatusOK, `{"status":true,"complete":true}`, false},
		"every key malformed":  {http.StatusOK, `{"status":true,"result":` + malformedOnly + `,"complete":true}`, false},
		"malformed, no marker": {http.StatusOK, `{"status":true,"result":` + malformedOnly + `}`, false},
	} {
		t.Run(name, func(t *testing.T) {
			ks := seededKeyStore(t)
			srv := keySyncServer(t, tc.code, tc.body)

			err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks)
			if (err != nil) != tc.wantErr {
				t.Fatalf("SyncKeysFromControlPlane error = %v, want error: %v", err, tc.wantErr)
			}
			assertSeededKeysKept(t, ks)
		})
	}

	t.Run("unreachable", func(t *testing.T) {
		ks := seededKeyStore(t)
		srv := keySyncServer(t, http.StatusOK, `{"status":true,"result":[],"complete":true}`)
		url := srv.URL
		srv.Close()

		if err := SyncKeysFromControlPlane(context.Background(), url, "", ks); err == nil {
			t.Fatal("SyncKeysFromControlPlane: want an error for an unreachable control plane")
		}
		assertSeededKeysKept(t, ks)
	})
}

// A control plane that predates the complete marker, or one that does not set
// it to true, gets today's behaviour: an empty set keeps keys synced earlier.
func TestSyncKeysFromControlPlane_EmptySetWithoutCompleteKeepsSyncedKeys(t *testing.T) {
	for name, body := range map[string]string{
		"marker missing": `{"status":true,"result":[]}`,
		"marker false":   `{"status":true,"result":[],"complete":false}`,
		"marker null":    `{"status":true,"result":[],"complete":null}`,
	} {
		t.Run(name, func(t *testing.T) {
			ks := seededKeyStore(t)
			srv := keySyncServer(t, http.StatusOK, body)

			if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
				t.Fatalf("SyncKeysFromControlPlane: %v", err)
			}
			assertSeededKeysKept(t, ks)
		})
	}
}

// A complete, non-empty key set replaces the synced keys as before: listed keys
// load, a synced key the set no longer lists goes, and the config key stays.
func TestSyncKeysFromControlPlane_CompleteNonEmptySetReplacesSyncedKeys(t *testing.T) {
	ks := seededKeyStore(t)
	body, err := json.Marshal(map[string]any{
		"status":   true,
		"complete": true,
		"result": []map[string]any{
			{"id": "key_a", "name": "synced-a", "key_hash": HashKey("sk-agentcc-synced-a")},
			{"id": "key_c", "name": "synced-c", "key_hash": HashKey("sk-agentcc-synced-c")},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := keySyncServer(t, http.StatusOK, string(body))

	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if k := ks.Authenticate("sk-agentcc-synced-a"); k == nil || k.ID != "key_a" {
		t.Errorf("key_a = %+v, want it kept", k)
	}
	if k := ks.Authenticate("sk-agentcc-synced-c"); k == nil || k.ID != "key_c" {
		t.Errorf("key_c = %+v, want it loaded", k)
	}
	if ks.Authenticate("sk-agentcc-synced-b") != nil || ks.Get("key_b") != nil {
		t.Error("key_b is no longer listed but is still in the store")
	}
	assertConfigKeyKept(t, ks)
	if n := ks.Count(); n != 3 {
		t.Errorf("Count() = %d, want 3", n)
	}
}

// A gateway that predates the complete marker reads the bulk response with an
// envelope of status and result only. Its decoder ignores unknown fields, so
// the marker leaves what it loads unchanged.
func TestKeySyncResponse_OlderGatewayEnvelopeIgnoresComplete(t *testing.T) {
	body := `{"status":true,"result":[{"id":"key_a","key_hash":"` + HashKey("sk-agentcc-synced-a") +
		`"}],"complete":true}`

	var older struct {
		Status bool                      `json:"status"`
		Result []*gatewayadmin.SyncedKey `json:"result"`
	}
	if err := json.NewDecoder(strings.NewReader(body)).Decode(&older); err != nil {
		t.Fatalf("older envelope failed to decode a response with complete: %v", err)
	}
	if !older.Status || len(older.Result) != 1 || older.Result[0].ID != "key_a" {
		t.Fatalf("older envelope = %+v, want status true and key_a", older)
	}
}

func TestSyncKeysFromControlPlane_KeysetPagination(t *testing.T) {
	hash1 := HashKey("sk-agentcc-page-one-key")
	hash2 := HashKey("sk-agentcc-page-two-key")
	cursor1 := "00000000-0000-0000-0000-000000000001"
	var seenQueries []string

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenQueries = append(seenQueries, r.URL.RawQuery)
		w.Header().Set("Content-Type", "application/json")
		afterID := r.URL.Query().Get("after_id")
		if afterID == "" {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"status":        true,
				"complete":      true,
				"next_after_id": cursor1,
				"result": []map[string]any{
					{"id": "k1", "name": "k1", "key_hash": hash1, "key_prefix": "sk-1"},
				},
			})
			return
		}
		if afterID == cursor1 {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"status":   true,
				"complete": true,
				"result": []map[string]any{
					{"id": "k2", "name": "k2", "key_hash": hash2, "key_prefix": "sk-2"},
				},
			})
			return
		}
		http.Error(w, "unexpected cursor", http.StatusBadRequest)
	}))
	defer srv.Close()

	ks := NewKeyStore(authCfg())
	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "adm", ks); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(seenQueries) != 2 {
		t.Fatalf("expected 2 paginated requests, got %d (%v)", len(seenQueries), seenQueries)
	}
	if k := ks.Authenticate("sk-agentcc-page-one-key"); k == nil || k.ID != "k1" {
		t.Fatal("expected key from page 1 in KeyStore")
	}
	if k := ks.Authenticate("sk-agentcc-page-two-key"); k == nil || k.ID != "k2" {
		t.Fatal("expected key from page 2 in KeyStore")
	}
}

func TestSyncKeysFromControlPlane_NonAdvancingCursorFailsWithoutMutatingStore(t *testing.T) {
	existingHash := HashKey("sk-agentcc-existing-key")
	ks := NewKeyStore(authCfg())
	ks.LoadFromHashes([]SyncedKey{{ID: "existing", KeyHash: existingHash}})

	cursor := "00000000-0000-0000-0000-000000000001"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"status":        true,
			"complete":      true,
			"next_after_id": cursor,
			"result":        []map[string]any{},
		})
	}))
	defer srv.Close()

	err := SyncKeysFromControlPlane(context.Background(), srv.URL, "adm", ks)
	if err == nil {
		t.Fatal("expected error for non-advancing cursor")
	}
	if k := ks.Authenticate("sk-agentcc-existing-key"); k == nil || k.ID != "existing" {
		t.Fatal("existing synced key must remain untouched when paginated pull fails")
	}
}
