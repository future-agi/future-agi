package cache

import (
	"fmt"
	"os"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
)

// Every cache backend in the tree, driven through the plugin with keys from
// two orgs and a key with no org. The exact (L1) backends are key-value
// stores, so the org has to be in the key; the semantic (L2) backends match
// on the text, so the org has to be in the filter. Both are checked here for
// every implementation that can run in-process.
//
// S3, GCS and Azure Blob are L1 key-value stores like disk and Redis: they
// store and fetch exactly the key the plugin hands them, so the key-derivation
// tests cover them. They need cloud credentials, so they are not run here.

// --- L1 -------------------------------------------------------------------

type exactBackendCase struct {
	name string
	make func(t *testing.T) cache.Backend
}

// redisTestTarget reads the Redis the cache tests may write to. It is opt-in
// and separate from TEST_REDIS_ADDR (which other packages default to
// localhost:6379 DB 0) so this suite never lands on a shared database by
// accident.
func redisTestTarget(t *testing.T) (addr string, db int) {
	addr = os.Getenv("TEST_CACHE_REDIS_ADDR")
	if addr == "" {
		t.Skip("set TEST_CACHE_REDIS_ADDR (and TEST_CACHE_REDIS_DB) to run the Redis cache backend case")
	}
	if v := os.Getenv("TEST_CACHE_REDIS_DB"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil {
			t.Fatalf("TEST_CACHE_REDIS_DB=%q: %v", v, err)
		}
		db = n
	}
	return addr, db
}

func exactBackends() []exactBackendCase {
	return []exactBackendCase{
		{"memory", func(t *testing.T) cache.Backend {
			return cache.NewMemoryBackend(cache.NewStore(1000))
		}},
		{"disk", func(t *testing.T) cache.Backend {
			d, err := cache.NewDiskBackend(t.TempDir(), 0, false, time.Hour)
			if err != nil {
				t.Fatalf("disk backend: %v", err)
			}
			t.Cleanup(d.Close)
			return d
		}},
		{"redis", func(t *testing.T) cache.Backend {
			addr, db := redisTestTarget(t)
			// A per-run prefix keeps this suite's keys apart from anything
			// else in the database; cleanup deletes exactly the keys it wrote
			// (never FLUSHDB) and the short plugin TTL is the backstop.
			prefix := fmt.Sprintf("agentcc-test:cache-org-scope:%d:", time.Now().UnixNano())
			r, err := cache.NewRedisBackend(addr, "", db, prefix, false, 2, 2*time.Second)
			if err != nil {
				t.Skipf("redis at %s db %d not reachable: %v", addr, db, err)
			}
			t.Cleanup(r.Close)
			return r
		}},
	}
}

func TestBackendMatrix_ExactNeverCrossesOrgs(t *testing.T) {
	for _, bc := range exactBackends() {
		t.Run(bc.name, func(t *testing.T) {
			backend := bc.make(t)
			p := New(backend, 30*time.Second)
			var written []string
			t.Cleanup(func() {
				for _, k := range written {
					backend.Delete(k)
				}
			})

			written = append(written, prime(t, p, orgA, "gpt-4o", franceQ, "org-a-secret"))

			if status, got := ask(p, orgB, "gpt-4o", franceQ); got != "" {
				t.Errorf("org B served org A's entry %q (status %q)", got, status)
			}
			if status, got := ask(p, "", "gpt-4o", franceQ); got != "" {
				t.Errorf("no-org key served org A's entry %q (status %q)", got, status)
			}
			if status, got := ask(p, orgA, "gpt-4o", franceQ); status != "hit_exact" || got != "org-a-secret" {
				t.Errorf("org A lost its own entry: status %q resp %q", status, got)
			}

			written = append(written, prime(t, p, "", "gpt-4o", franceQ, "no-org-resp"))
			if status, got := ask(p, orgB, "gpt-4o", franceQ); got != "" {
				t.Errorf("org B served the no-org entry %q (status %q)", got, status)
			}
			if status, got := ask(p, "", "gpt-4o", franceQ); status != "hit_exact" || got != "no-org-resp" {
				t.Errorf("no-org lost its own entry: status %q resp %q", status, got)
			}
			if status, got := ask(p, orgA, "gpt-4o", franceQ); got != "org-a-secret" {
				t.Errorf("org A served %q after a no-org write (status %q), want its own entry", got, status)
			}
		})
	}
}

// --- L2 -------------------------------------------------------------------

type semanticBackendCase struct {
	name string
	make func(t *testing.T) cache.SemanticBackend
}

func semanticBackends() []semanticBackendCase {
	return []semanticBackendCase{
		{"memory", func(t *testing.T) cache.SemanticBackend {
			return cache.NewMemorySemanticBackend(cache.NewSemanticStore(1000))
		}},
		{"trajectdb", func(t *testing.T) cache.SemanticBackend {
			f := newFakeTrajectDB(t)
			b, err := cache.NewTrajectDBBackend(f.srv.URL, "default", "agentcc_semantic_cache", "test-key", 2*time.Second)
			if err != nil {
				t.Fatalf("TrajectDB backend: %v", err)
			}
			return b
		}},
	}
}

// newSemanticPlugin pairs a semantic backend with an in-memory exact layer.
// The tests ask with the same words written another way, which has a different exact key,
// so a hit can only come from the semantic layer.
func newSemanticPlugin(sem cache.SemanticBackend) *Plugin {
	p := NewFromStore(cache.NewStore(1000), 5*time.Minute)
	p.SetSemanticStore(sem)
	return p
}

func TestBackendMatrix_SemanticNeverCrossesOrgs(t *testing.T) {
	for _, bc := range semanticBackends() {
		t.Run(bc.name, func(t *testing.T) {
			t.Run("org B never gets org A's entry", func(t *testing.T) {
				p := newSemanticPlugin(bc.make(t))
				prime(t, p, orgA, "gpt-4o", franceQ, "org-a-secret")
				if status, got := ask(p, orgB, "gpt-4o", franceQNear); got != "" {
					t.Fatalf("org B served org A's entry %q (status %q)", got, status)
				}
			})
			t.Run("same org still hits", func(t *testing.T) {
				p := newSemanticPlugin(bc.make(t))
				prime(t, p, orgA, "gpt-4o", franceQ, "org-a-resp")
				if status, got := ask(p, orgA, "gpt-4o", franceQNear); status != "hit_semantic" || got != "org-a-resp" {
					t.Fatalf("status %q resp %q, want hit_semantic org-a-resp", status, got)
				}
			})
			t.Run("no-org and org partitions are separate", func(t *testing.T) {
				p := newSemanticPlugin(bc.make(t))
				prime(t, p, orgA, "gpt-4o", franceQ, "org-a-secret")
				if status, got := ask(p, "", "gpt-4o", franceQNear); got != "" {
					t.Fatalf("no-org key served org A's entry %q (status %q)", got, status)
				}
				prime(t, p, "", "gpt-4o", franceQ, "no-org-resp")
				if status, got := ask(p, orgB, "gpt-4o", franceQNear); got != "" {
					t.Fatalf("org B served the no-org entry %q (status %q)", got, status)
				}
				if status, got := ask(p, "", "gpt-4o", franceQNear); status != "hit_semantic" || got != "no-org-resp" {
					t.Fatalf("no-org lost its own entry: status %q resp %q", status, got)
				}
			})
		})
	}
}

func TestBackendMatrix_OnlyTheSameTextHits(t *testing.T) {
	const stored = "Check status for invoice INV-1001 and order ORD_123"
	for _, bc := range semanticBackends() {
		t.Run(bc.name, func(t *testing.T) {
			sem := bc.make(t)
			scope := cache.OrgScope(orgA)
			sem.Set(scope, "0123456789abcdef0123456789abcdef", stored, "gpt-4o", makeResp("stored"), time.Hour)
			for _, text := range []string{stored, "check STATUS for invoice inv-1001 and order ord_123", "Check  status for  invoice INV-1001 and order ORD_123", stored + "."} {
				if hit := sem.Search(scope, text, "gpt-4o"); hit == nil || hit.ID != "stored" {
					t.Errorf("%q missed: %+v", text, hit)
				}
			}
			for _, text := range []string{"Check status for invoice INV-1002 and order ORD_123", "Check status for order ORD_123 and invoice INV-1001", "Check status for invoice INV-1001 and order ORD_123 please", stored + "?"} {
				if hit := sem.Search(scope, text, "gpt-4o"); hit != nil {
					t.Errorf("%q was served the answer to %q", text, stored)
				}
			}
		})
	}
}
