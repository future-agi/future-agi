package auth

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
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
		if c := r.URL.Query().Get("cursor"); c != "" {
			n, err := strconv.Atoi(strings.TrimPrefix(c, "page-"))
			if err != nil || n < 1 || n >= len(pages) {
				http.NotFound(w, r)
				return
			}
			i = n
		}
		body := map[string]any{"status": true, "result": pages[i]}
		if i+1 < len(pages) {
			body["next_cursor"] = fmt.Sprintf("page-%d", i+1)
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
		if q.Get("page_size") != strconv.Itoa(keySyncPageSize) {
			t.Errorf("request %d page_size = %q, want %d", i, q.Get("page_size"), keySyncPageSize)
		}
		if q.Get("cursor") != wantCursors[i] {
			t.Errorf("request %d cursor = %q, want %q", i, q.Get("cursor"), wantCursors[i])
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
		if r.URL.Query().Get("cursor") == "" {
			json.NewEncoder(w).Encode(map[string]any{
				"status":      true,
				"result":      []map[string]any{keyEntry("key_a", "sk-agentcc-a")},
				"next_cursor": "page-1",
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
				case r.URL.Query().Get("cursor") == "":
					json.NewEncoder(w).Encode(map[string]any{
						"status":      true,
						"result":      []map[string]any{keyEntry("key_new", "sk-agentcc-new")},
						"next_cursor": "page-1",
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
			"next_cursor": "same",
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
			"next_cursor": fmt.Sprintf("page-%d", n),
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
