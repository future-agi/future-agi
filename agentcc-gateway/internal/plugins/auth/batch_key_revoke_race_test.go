package auth

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"sync"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// Every batch item here comes from batchRaceIP.
const (
	batchRaceOrg     = "org-a"
	batchRaceIP      = "192.0.2.1"
	batchRaceOtherIP = "198.51.100.1"
)

// batchKeyCheck returns the status that one check of a batch item's key gives
// the item with ctx's key principal: 200 when it is admitted. It fails the test
// when an admission is for another key or organization, or when a refusal is
// neither the usual 401 nor the 403 of the key's allowed_ips.
type batchKeyCheck func(t *testing.T, ctx context.Context) int

// batchKeyChecks are the two places that check a batch item's key: the auth
// plugin and the key gate.
var batchKeyChecks = map[string]func(ks *authpkg.KeyStore) batchKeyCheck{
	"plugin": func(ks *authpkg.KeyStore) batchKeyCheck {
		plugin := New(ks, true)
		return func(t *testing.T, ctx context.Context) int {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["client_ip"] = batchRaceIP
			res := plugin.ProcessRequest(ctx, rc)
			if res.Error != nil {
				meta, _ := res.Error.Metadata.(map[string]string)
				checkBatchRefusal(t, res.Error.Status, res.Error.Code, meta["reason"])
				return res.Error.Status
			}
			keyID, orgID, _ := authpkg.BatchKeyPrincipal(ctx)
			if res.Action != pipeline.Continue || rc.Metadata["auth_key_id"] != keyID || rc.Metadata["key_org_id"] != orgID {
				t.Errorf("admitted with action %v as key %q of org %q, want key %q of org %q",
					res.Action, rc.Metadata["auth_key_id"], rc.Metadata["key_org_id"], keyID, orgID)
			}
			return http.StatusOK
		}
	},
	"gate": func(ks *authpkg.KeyStore) batchKeyCheck {
		return func(t *testing.T, ctx context.Context) int {
			gate := middleware.KeyAuthScoped(ks, true, nil, middleware.KeyScopes{})(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				keyID, orgID, _ := authpkg.BatchKeyPrincipal(r.Context())
				if id, ok := middleware.KeyIdentity(r.Context()); !ok || id.KeyID != keyID || id.OrgID != orgID {
					t.Errorf("admitted as key %q of org %q, want key %q of org %q", id.KeyID, id.OrgID, keyID, orgID)
				}
			}))
			rec := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			gate.ServeHTTP(rec, req.WithContext(middleware.WithClientIP(ctx, batchRaceIP)))
			if rec.Code != http.StatusOK {
				var body models.ErrorResponse
				if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
					t.Errorf("status %d with body %q: %v", rec.Code, rec.Body.String(), err)
				}
				meta, _ := body.Error.Metadata.(map[string]any)
				checkBatchRefusal(t, rec.Code, body.Error.Code, meta["reason"])
			}
			return rec.Code
		}
	},
}

func checkBatchRefusal(t *testing.T, status int, code string, reason any) {
	t.Helper()
	switch {
	case status == http.StatusUnauthorized && code == "invalid_api_key" && reason == middleware.ReasonMissingAPIKey:
	case status == http.StatusForbidden && code == "permission_denied":
	default:
		t.Errorf("refused with %d %s (%v), want 401 invalid_api_key (missing_api_key) or 403 permission_denied", status, code, reason)
	}
}

// raceBatchKeyChecks runs read in 8 goroutines and repeats write until the last
// of them returns.
func raceBatchKeyChecks(read, write func()) {
	const readers = 8
	var wg sync.WaitGroup
	wg.Add(readers)
	for range readers {
		go func() {
			defer wg.Done()
			read()
		}()
	}
	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	for {
		write()
		select {
		case <-done:
			return
		default:
		}
	}
}

// A batch item's key is checked while the store changes it. Run with -race.
func TestBatchKeyCheckDoesNotRaceAKeyChange(t *testing.T) {
	const checks = 200 // by each goroutine
	for name, newCheck := range batchKeyChecks {
		t.Run(name+"/revoke", func(t *testing.T) {
			ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
			check := newCheck(ks)
			key, _ := ks.Create("batch", "owner", nil, nil, map[string]string{"org_id": batchRaceOrg})
			ctx := authpkg.WithBatchKeyPrincipal(context.Background(), key.ID, batchRaceOrg)
			if got := check(t, ctx); got != http.StatusOK {
				t.Fatalf("active key: status %d, want 200", got)
			}
			raceBatchKeyChecks(func() {
				refused := false
				for range checks {
					got := check(t, ctx)
					if got == http.StatusForbidden || (refused && got == http.StatusOK) {
						t.Errorf("status %d, refused before: %v", got, refused)
						return
					}
					refused = got != http.StatusOK
				}
			}, func() {
				// Each revoke writes the key again.
				if !ks.Revoke(key.ID) {
					t.Error("key not revoked")
				}
			})
			if got := check(t, ctx); got != http.StatusUnauthorized {
				t.Fatalf("revoked key: status %d, want 401", got)
			}
		})

		// Every update leaves the key active and open to the item's address.
		t.Run(name+"/update", func(t *testing.T) {
			ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
			check := newCheck(ks)
			key, _ := ks.Create("batch", "owner", nil, nil, map[string]string{"org_id": batchRaceOrg})
			ctx := authpkg.WithBatchKeyPrincipal(context.Background(), key.ID, batchRaceOrg)
			lists := [][]string{{batchRaceIP}, {batchRaceOtherIP, "192.0.2.0/24"}}
			updates := 0
			raceBatchKeyChecks(func() {
				for range checks {
					if got := check(t, ctx); got != http.StatusOK {
						t.Errorf("status %d during an update, want 200", got)
						return
					}
				}
			}, func() {
				updates++
				expires := time.Now().Add(time.Hour)
				label := map[string]string{"label": strconv.Itoa(updates)}
				ips := lists[updates%len(lists)]
				if _, err := ks.UpdateVersionedWithExpiry(key.ID, 0, nil, nil, nil, nil, label, ips, &authpkg.KeyExpiry{At: &expires}); err != nil {
					t.Error(err)
				}
			})
		})

		// A sync replaces the key, moves it to another organization and deletes it.
		t.Run(name+"/sync", func(t *testing.T) {
			ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
			check := newCheck(ks)
			ctx := authpkg.WithBatchKeyPrincipal(context.Background(), "key_batch", batchRaceOrg)
			row := func(id, orgID, ip string) []authpkg.SyncedKey {
				metadata := map[string]string{"org_id": orgID}
				return []authpkg.SyncedKey{{ID: id, KeyHash: authpkg.HashKey(id), AllowedIPs: []string{ip}, Metadata: metadata}}
			}
			lists := []struct {
				name string
				keys []authpkg.SyncedKey
				want int
			}{
				{"listed", row("key_batch", batchRaceOrg, batchRaceIP), http.StatusOK},
				{"listed for another address", row("key_batch", batchRaceOrg, batchRaceOtherIP), http.StatusForbidden},
				{"listed for another org", row("key_batch", "org-b", batchRaceIP), http.StatusUnauthorized},
				{"deleted", row("key_other", batchRaceOrg, batchRaceIP), http.StatusUnauthorized},
			}
			raceBatchKeyChecks(func() {
				for range checks {
					check(t, ctx)
				}
			}, func() {
				for _, list := range lists {
					ks.SyncFromHashes(list.keys)
					if got := check(t, ctx); got != list.want {
						t.Errorf("%s: status %d, want %d", list.name, got, list.want)
					}
				}
			})
		})
	}
}

func TestBatchKeyCheckAdmitsOnlyAnActiveKeyOfItsOrg(t *testing.T) {
	ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	org := map[string]string{"org_id": batchRaceOrg}
	// The second list lacks the key of the first, which deletes it.
	for _, id := range []string{"key_deleted", "key_listed"} {
		ks.SyncFromHashes([]authpkg.SyncedKey{{ID: id, KeyHash: authpkg.HashKey(id), Metadata: org}})
	}
	past := time.Now().Add(-time.Hour)
	active, _ := ks.Create("active", "owner", nil, nil, org)
	noOrg, _ := ks.Create("no-org", "owner", nil, nil, nil)
	expired, _ := ks.CreateExpiring("expired", "owner", nil, nil, org, "", &past)
	revoked, _ := ks.Create("revoked", "owner", nil, nil, org)
	if !ks.Revoke(revoked.ID) {
		t.Fatal("key not revoked")
	}
	ipAllowed, _ := ks.Create("ip-allowed", "owner", nil, nil, org)
	ipRefused, _ := ks.Create("ip-refused", "owner", nil, nil, org)
	for id, ip := range map[string]string{ipAllowed.ID: batchRaceIP, ipRefused.ID: batchRaceOtherIP} {
		if _, err := ks.SetAllowedIPs(id, []string{ip}); err != nil {
			t.Fatal(err)
		}
	}

	for name, newCheck := range batchKeyChecks {
		check := newCheck(ks)
		for _, tc := range []struct {
			name, keyID, orgID string
			want               int
		}{
			{"active", active.ID, batchRaceOrg, http.StatusOK},
			{"synced", "key_listed", batchRaceOrg, http.StatusOK},
			{"no org on key or item", noOrg.ID, "", http.StatusOK},
			{"allowed address", ipAllowed.ID, batchRaceOrg, http.StatusOK},
			{"refused address", ipRefused.ID, batchRaceOrg, http.StatusForbidden},
			{"revoked", revoked.ID, batchRaceOrg, http.StatusUnauthorized},
			{"expired", expired.ID, batchRaceOrg, http.StatusUnauthorized},
			{"unknown", "key_unknown", batchRaceOrg, http.StatusUnauthorized},
			{"deleted", "key_deleted", batchRaceOrg, http.StatusUnauthorized},
			{"wrong org", active.ID, "org-b", http.StatusUnauthorized},
			{"no org on the item", active.ID, "", http.StatusUnauthorized},
			{"no org on the key", noOrg.ID, batchRaceOrg, http.StatusUnauthorized},
		} {
			t.Run(name+"/"+tc.name, func(t *testing.T) {
				ctx := authpkg.WithBatchKeyPrincipal(context.Background(), tc.keyID, tc.orgID)
				if got := check(t, ctx); got != tc.want {
					t.Fatalf("status %d, want %d", got, tc.want)
				}
			})
		}
	}
}

// The key gate reads the identity and the metadata of the copy: they are the
// stored key's, and a later change of that key does not reach the copy.
func TestSnapshotActiveForOrgKeepsTheIdentityItWasTakenWith(t *testing.T) {
	ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Name: "config", Key: "sk-config", KeyType: "internal", Metadata: map[string]string{"org_id": batchRaceOrg}},
	}})
	metadata := map[string]string{"org_id": batchRaceOrg, "user_id": "00000000-0000-4000-8000-000000000001"}
	person, _ := ks.Create("person", "owner", nil, nil, metadata)
	for name, id := range map[string]string{"config key": ks.Lookup("sk-config").ID, "person's key": person.ID} {
		t.Run(name, func(t *testing.T) {
			if _, err := ks.SetAllowedIPs(id, []string{batchRaceIP}); err != nil {
				t.Fatal(err)
			}
			want := ks.Identity(ks.Get(id))
			got := ks.SnapshotActiveForOrg(id, batchRaceOrg)
			if got == nil || got == ks.Get(id) {
				t.Fatalf("snapshot = %p, want a copy of the stored key", got)
			}
			if _, err := ks.SetAllowedIPs(id, []string{batchRaceOtherIP}); err != nil {
				t.Fatal(err)
			}
			if _, err := ks.Update(id, nil, nil, nil, nil, map[string]string{"label": "new"}); err != nil {
				t.Fatal(err)
			}
			if !ks.Revoke(id) {
				t.Fatal("key not revoked")
			}
			if ks.Identity(got) != want {
				t.Errorf("identity = %+v, want %+v", ks.Identity(got), want)
			}
			if _, set := ks.MetadataOf(got)["label"]; set || !got.IsActive() || len(got.AllowedIPs) != 1 || got.AllowedIPs[0] != batchRaceIP {
				t.Errorf("snapshot changed with the key: metadata %v, status %q, allowed_ips %v", got.Metadata, got.Status, got.AllowedIPs)
			}
			if ks.SnapshotActiveForOrg(id, batchRaceOrg) != nil {
				t.Error("snapshot of a revoked key")
			}
		})
	}
}
