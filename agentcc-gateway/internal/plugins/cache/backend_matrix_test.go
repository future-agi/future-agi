package cache

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Every cache backend in the tree, driven through the plugin with keys from
// two orgs and a key with no org. The exact (L1) backends are key-value
// stores, so the org has to be in the key; the semantic (L2) backends search
// by similarity, so the org has to be in the filter. Both are checked here for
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
	// make returns the backend and a function that plants an entry the way
	// the backend's pre-scoping version wrote it (no scope field), or nil
	// when the backend holds nothing across a restart.
	make func(t *testing.T) (cache.SemanticBackend, func(model, prompt, respID string))
}

const (
	testDims      = 256
	testThreshold = 0.8
)

func legacyResponseJSON(respID string) string {
	b, _ := json.Marshal(makeResp(respID))
	return string(b)
}

func semanticBackends() []semanticBackendCase {
	expires := func() int64 { return time.Now().Add(time.Hour).Unix() }
	return []semanticBackendCase{
		{"memory", func(t *testing.T) (cache.SemanticBackend, func(string, string, string)) {
			return cache.NewMemorySemanticBackend(cache.NewSemanticStore(testThreshold, testDims, 1000)), nil
		}},
		{"qdrant", func(t *testing.T) (cache.SemanticBackend, func(string, string, string)) {
			f := newFakeQdrant(t)
			b, err := cache.NewQdrantBackend(f.srv.URL, "agentcc_cache", "", testThreshold, testDims, 2*time.Second)
			if err != nil {
				t.Fatalf("qdrant backend: %v", err)
			}
			legacy := func(model, prompt, respID string) {
				f.mu.Lock()
				defer f.mu.Unlock()
				id := fmt.Sprintf("%032x", len(f.points)+1)
				f.points[id] = &fakePoint{id: id, vector: cache.Vectorize(prompt, testDims), payload: map[string]any{
					"model": model, "cache_key": id, "response": legacyResponseJSON(respID), "expires_at": float64(expires()),
				}}
			}
			return b, legacy
		}},
		{"pinecone", func(t *testing.T) (cache.SemanticBackend, func(string, string, string)) {
			f := newFakePinecone(t)
			b, err := cache.NewPineconeBackend(f.srv.URL, "test-key", testThreshold, testDims, 2*time.Second)
			if err != nil {
				t.Fatalf("pinecone backend: %v", err)
			}
			legacy := func(model, prompt, respID string) {
				f.mu.Lock()
				defer f.mu.Unlock()
				id := fmt.Sprintf("legacy-%d", len(f.vectors)+1)
				f.vectors[id] = &fakePoint{id: id, vector: cache.Vectorize(prompt, testDims), payload: map[string]any{
					"model": model, "cache_key": id, "response": legacyResponseJSON(respID), "expires_at": float64(expires()),
				}}
			}
			return b, legacy
		}},
		{"weaviate", func(t *testing.T) (cache.SemanticBackend, func(string, string, string)) {
			f := newFakeWeaviate(t, "AgentccSemanticCache")
			b, err := cache.NewWeaviateBackend(f.srv.URL, "", "", testThreshold, testDims, 2*time.Second)
			if err != nil {
				t.Fatalf("weaviate backend: %v", err)
			}
			legacy := func(model, prompt, respID string) {
				f.mu.Lock()
				defer f.mu.Unlock()
				f.objects = append(f.objects, &fakePoint{vector: cache.Vectorize(prompt, testDims), payload: map[string]any{
					"cache_key": "legacy", "model_name": model, "response_json": legacyResponseJSON(respID), "expires_at": float64(expires()),
				}})
			}
			return b, legacy
		}},
	}
}

// newSemanticPlugin pairs a semantic backend with an in-memory exact layer.
// The tests ask with a near-duplicate prompt, which has a different exact key,
// so a hit can only come from the semantic layer.
func newSemanticPlugin(sem cache.SemanticBackend) *Plugin {
	p := NewFromStore(cache.NewStore(1000), 5*time.Minute)
	p.SetSemanticStore(sem)
	return p
}

func TestBackendMatrix_SemanticNeverCrossesOrgs(t *testing.T) {
	for _, bc := range semanticBackends() {
		t.Run(bc.name, func(t *testing.T) {
			t.Run("org B never gets org A's near-duplicate", func(t *testing.T) {
				sem, _ := bc.make(t)
				p := newSemanticPlugin(sem)
				prime(t, p, orgA, "gpt-4o", franceQ, "org-a-secret")
				if status, got := ask(p, orgB, "gpt-4o", franceQNear); got != "" {
					t.Fatalf("org B served org A's entry %q (status %q)", got, status)
				}
			})
			t.Run("same org still hits", func(t *testing.T) {
				sem, _ := bc.make(t)
				p := newSemanticPlugin(sem)
				prime(t, p, orgA, "gpt-4o", franceQ, "org-a-resp")
				if status, got := ask(p, orgA, "gpt-4o", franceQNear); status != "hit_semantic" || got != "org-a-resp" {
					t.Fatalf("status %q resp %q, want hit_semantic org-a-resp", status, got)
				}
			})
			t.Run("no-org and org partitions are separate", func(t *testing.T) {
				sem, _ := bc.make(t)
				p := newSemanticPlugin(sem)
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
			t.Run("entries written before scoping are never served", func(t *testing.T) {
				sem, legacy := bc.make(t)
				if legacy == nil {
					t.Skip("in-memory backend holds nothing across a deploy")
				}
				p := newSemanticPlugin(sem)
				legacy("gpt-4o", franceQ, "pre-deploy-entry")
				for _, org := range []string{orgA, orgB, ""} {
					if status, got := ask(p, org, "gpt-4o", franceQNear); got != "" {
						t.Errorf("org %q served pre-scoping entry %q (status %q)", org, got, status)
					}
				}
			})
		})
	}
}

// The scope filter has to reach the vector store, not just the plugin. These
// pin the wire shape each remote backend sends.

func TestQdrantSearchSendsScopeFilter(t *testing.T) {
	f := newFakeQdrant(t)
	b, err := cache.NewQdrantBackend(f.srv.URL, "agentcc_cache", "", testThreshold, testDims, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	p := newSemanticPlugin(b)
	prime(t, p, orgA, "gpt-4o", franceQ, "org-a")
	ask(p, orgA, "gpt-4o", franceQNear)

	f.mu.Lock()
	defer f.mu.Unlock()
	var found bool
	for _, cond := range f.lastMust {
		var key string
		_ = json.Unmarshal(cond["key"], &key)
		if key != "cache_scope" {
			continue
		}
		var m struct {
			Value string `json:"value"`
		}
		_ = json.Unmarshal(cond["match"], &m)
		found = m.Value != ""
	}
	if !found {
		t.Fatalf("qdrant search filter has no cache_scope match: %v", f.lastMust)
	}
	var indexed bool
	for _, ix := range f.indexes {
		indexed = indexed || ix == "cache_scope:keyword"
	}
	if !indexed {
		t.Errorf("qdrant backend did not request a keyword index on cache_scope (got %v)", f.indexes)
	}
}

func TestPineconeQuerySendsScopeFilter(t *testing.T) {
	f := newFakePinecone(t)
	b, err := cache.NewPineconeBackend(f.srv.URL, "test-key", testThreshold, testDims, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	p := newSemanticPlugin(b)
	prime(t, p, orgA, "gpt-4o", franceQ, "org-a")
	ask(p, orgA, "gpt-4o", franceQNear)

	f.mu.Lock()
	defer f.mu.Unlock()
	cond, ok := f.lastFilter["cache_scope"].(map[string]any)
	if !ok || cond["$eq"] == nil || cond["$eq"] == "" {
		t.Fatalf("pinecone query filter has no cache_scope $eq: %v", f.lastFilter)
	}
}

// model is caller input that Weaviate's backend puts inside a GraphQL query.
// Unescaped, a model name with a quote in it could close its operand and
// rewrite the where clause, the scope filter included.
func TestWeaviateSearchSendsScopeFilterAndEscapesModel(t *testing.T) {
	f := newFakeWeaviate(t, "AgentccSemanticCache")
	b, err := cache.NewWeaviateBackend(f.srv.URL, "", "", testThreshold, testDims, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	prop, ok := f.properties["cache_scope"]
	f.mu.Unlock()
	if !ok || prop["tokenization"] != "field" {
		t.Errorf("weaviate class has no field-tokenized cache_scope property: %v", prop)
	}

	p := newSemanticPlugin(b)
	prime(t, p, orgA, "gpt-4o", franceQ, "org-a-secret")

	injected := `gpt-4o"}, {path: ["model_name"], operator: Equal, valueText: "gpt-4o`
	if status, got := ask(p, orgB, injected, franceQNear); got != "" {
		t.Fatalf("org B with an injected model name was served %q (status %q)", got, status)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	var scopeOp, modelOp *weaviateOperand
	for i := range f.lastOperands {
		switch f.lastOperands[i].Path {
		case "cache_scope":
			scopeOp = &f.lastOperands[i]
		case "model_name":
			modelOp = &f.lastOperands[i]
		}
	}
	if scopeOp == nil || scopeOp.Text == nil || *scopeOp.Text == "" {
		t.Fatalf("weaviate where clause has no cache_scope operand: %+v", f.lastOperands)
	}
	// The model operand carries the semantic partition, which starts with the
	// model name and ends with a hash of the rest of the request: the injected
	// name must arrive inside that one literal.
	if modelOp == nil || modelOp.Text == nil || !strings.HasPrefix(*modelOp.Text, injected+"|ctx=") {
		t.Fatalf("model name did not round-trip as one literal: %+v", f.lastOperands)
	}
	if len(f.lastOperands) != 4 {
		t.Fatalf("where clause has %d operands, want 4 (scope, model, expiry, cache_entity_sig): %+v", len(f.lastOperands), f.lastOperands)
	}
}

// A class created before scoping existed gets the property added on start-up.
func TestWeaviateAddsScopePropertyToExistingClass(t *testing.T) {
	f := newFakeWeaviate(t, "AgentccSemanticCache")
	f.mu.Lock()
	f.classMade = true
	f.properties["cache_key"] = map[string]any{"name": "cache_key", "dataType": []any{"text"}}
	f.mu.Unlock()
	if _, err := cache.NewWeaviateBackend(f.srv.URL, "", "", testThreshold, testDims, 2*time.Second); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if prop, ok := f.properties["cache_scope"]; !ok || prop["tokenization"] != "field" {
		t.Fatalf("existing class was not given a field-tokenized cache_scope property: %v", f.properties)
	}
	if prop, ok := f.properties["cache_entity_sig"]; !ok || prop["tokenization"] != "field" {
		t.Fatalf("existing class was not given a field-tokenized cache_entity_sig property: %v", f.properties)
	}
}

// All four semantic backends (memory, Qdrant, Pinecone, Weaviate) must enforce
// text-aware identifier separation and fail closed on legacy entries written
// without cache_entity_sig metadata.
func TestBackendMatrix_SemanticTextAwareIdentifierGuardAndFailClosed(t *testing.T) {
	const permissiveThreshold = 0.50
	expires := func() int64 { return time.Now().Add(time.Hour).Unix() }

	type guardBackendCase struct {
		name string
		make func(t *testing.T) (
			backend cache.SemanticBackend,
			plantLegacyScoped func(scope, model, prompt, respID string),
		)
	}

	cases := []guardBackendCase{
		{"memory", func(t *testing.T) (cache.SemanticBackend, func(string, string, string, string)) {
			store := cache.NewSemanticStore(permissiveThreshold, testDims, 1000)
			b := cache.NewMemorySemanticBackend(store)
			plant := func(scope, model, prompt, respID string) {
				store.Set(scope, "legacy-mem", cache.Vectorize(prompt, testDims), model, makeResp(respID), time.Hour)
			}
			return b, plant
		}},
		{"qdrant", func(t *testing.T) (cache.SemanticBackend, func(string, string, string, string)) {
			f := newFakeQdrant(t)
			b, err := cache.NewQdrantBackend(f.srv.URL, "agentcc_cache", "", permissiveThreshold, testDims, 2*time.Second)
			if err != nil {
				t.Fatalf("qdrant backend: %v", err)
			}
			plant := func(scope, model, prompt, respID string) {
				f.mu.Lock()
				defer f.mu.Unlock()
				id := fmt.Sprintf("%032x", len(f.points)+100)
				f.points[id] = &fakePoint{
					id:     id,
					vector: cache.Vectorize(prompt, testDims),
					payload: map[string]any{
						"cache_scope": scope,
						"model":       model,
						"cache_key":   id,
						"response":    legacyResponseJSON(respID),
						"expires_at":  float64(expires()),
					},
				}
			}
			return b, plant
		}},
		{"pinecone", func(t *testing.T) (cache.SemanticBackend, func(string, string, string, string)) {
			f := newFakePinecone(t)
			b, err := cache.NewPineconeBackend(f.srv.URL, "test-key", permissiveThreshold, testDims, 2*time.Second)
			if err != nil {
				t.Fatalf("pinecone backend: %v", err)
			}
			plant := func(scope, model, prompt, respID string) {
				f.mu.Lock()
				defer f.mu.Unlock()
				id := fmt.Sprintf("legacy-scoped-%d", len(f.vectors)+1)
				f.vectors[id] = &fakePoint{
					id:     id,
					vector: cache.Vectorize(prompt, testDims),
					payload: map[string]any{
						"cache_scope": scope,
						"model":       model,
						"cache_key":   id,
						"response":    legacyResponseJSON(respID),
						"expires_at":  float64(expires()),
					},
				}
			}
			return b, plant
		}},
		{"weaviate", func(t *testing.T) (cache.SemanticBackend, func(string, string, string, string)) {
			f := newFakeWeaviate(t, "AgentccSemanticCache")
			b, err := cache.NewWeaviateBackend(f.srv.URL, "", "", permissiveThreshold, testDims, 2*time.Second)
			if err != nil {
				t.Fatalf("weaviate backend: %v", err)
			}
			plant := func(scope, model, prompt, respID string) {
				f.mu.Lock()
				defer f.mu.Unlock()
				f.objects = append(f.objects, &fakePoint{
					vector: cache.Vectorize(prompt, testDims),
					payload: map[string]any{
						"cache_scope":   scope,
						"cache_key":     "legacy-scoped",
						"model_name":    model,
						"response_json": legacyResponseJSON(respID),
						"expires_at":    float64(expires()),
					},
				})
			}
			return b, plant
		}},
	}

	for _, bc := range cases {
		t.Run(bc.name, func(t *testing.T) {
			t.Run("different identifiers never reuse cached reply via plugin", func(t *testing.T) {
				sem, _ := bc.make(t)
				p := newSemanticPlugin(sem)
				promptA := "Please summarize the monthly billing invoice and payment history for customer account user_123 in full detail"
				promptB := "Please summarize the monthly billing invoice and payment history for customer account user_456 in full detail"
				promptASame := "Please summarize the monthly billing invoice and payment history for customer account user_123 in full detail."

				prime(t, p, orgA, "gpt-4o", promptA, "reply-user-123")
				if status, got := ask(p, orgA, "gpt-4o", promptB); got != "" {
					t.Fatalf("user_456 reused user_123 cached reply %q (status %q)", got, status)
				}
				if status, got := ask(p, orgA, "gpt-4o", promptASame); status != "hit_semantic" || got != "reply-user-123" {
					t.Fatalf("matching identifier prompt missed: status=%q got=%q", status, got)
				}
			})

			t.Run("different invoice and order IDs miss even with identical vector", func(t *testing.T) {
				sem, _ := bc.make(t)
				ta, ok := sem.(cache.TextAwareSemanticBackend)
				if !ok {
					t.Fatalf("%s backend does not implement TextAwareSemanticBackend", bc.name)
				}
				scope := cache.OrgScope(orgA)
				vec := cache.Vectorize("Check status for invoice INV-1001 and order ORD_123", testDims)
				key := "0123456789abcdef0123456789abcdef"
				ta.SetWithText(scope, key, "Check status for invoice INV-1001 and order ORD_123", vec, "gpt-4o", makeResp("inv-1001-reply"), time.Hour)

				if hit := ta.SearchWithText(scope, "Check status for invoice INV-1002 and order ORD_123", vec, "gpt-4o"); hit != nil {
					t.Fatalf("differing invoice ID hit with identical vector: %+v", hit)
				}
				if hit := ta.SearchWithText(scope, "Check status for invoice INV-1001 and order ORD_456", vec, "gpt-4o"); hit != nil {
					t.Fatalf("differing order ID hit with identical vector: %+v", hit)
				}
				if hit := ta.SearchWithText(scope, "Check status for invoice INV-1001 and order ORD_123?", vec, "gpt-4o"); hit == nil || hit.Response.ID != "inv-1001-reply" {
					t.Fatalf("matching invoice/order ID missed: %+v", hit)
				}
			})

			t.Run("legacy entry lacking cache_entity_sig fails closed", func(t *testing.T) {
				sem, plantLegacyScoped := bc.make(t)
				ta, ok := sem.(cache.TextAwareSemanticBackend)
				if !ok {
					t.Fatalf("%s backend does not implement TextAwareSemanticBackend", bc.name)
				}
				scope := cache.OrgScope(orgA)
				prompt := "What is the capital of France?"
				plantLegacyScoped(scope, "gpt-4o", prompt, "legacy-unguarded-reply")

				// Even with identical scope, model, and vector (sim == 1.0) and a prompt
				// with no distinctive tokens, missing cache_entity_sig must fail closed.
				if hit := ta.SearchWithText(scope, prompt, cache.Vectorize(prompt, testDims), "gpt-4o"); hit != nil {
					t.Fatalf("legacy metadata-less entry returned hit %+v; want fail-closed miss", hit)
				}
			})
		})
	}
}

// Defense-in-depth: even if a vector store ignores query filters and returns an
// entry missing or mismatching cache_entity_sig, every remote backend must fail
// closed in Go rather than serving the unverified hit.
func TestRemoteBackendsRejectUnfilteredOrMismatchedEntitySig(t *testing.T) {
	respJSON, _ := json.Marshal(&models.ChatCompletionResponse{ID: "rogue-hit", Model: "gpt-4o"})
	prompt := "Show balance for user_123"
	vec := cache.Vectorize(prompt, testDims)
	wrongSig := cache.EntityGuardToken("Show balance for user_456")

	for _, payloadSig := range []string{"", wrongSig} {
		label := "missing_sig"
		if payloadSig != "" {
			label = "mismatched_sig"
		}
		t.Run("qdrant/"+label, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/points/search") {
					pl := map[string]any{"response": string(respJSON)}
					if payloadSig != "" {
						pl["cache_entity_sig"] = payloadSig
					}
					writeJSON(w, 200, map[string]any{"result": []map[string]any{{"score": 0.99, "payload": pl}}})
					return
				}
				writeJSON(w, 200, map[string]any{"result": true})
			}))
			defer srv.Close()
			b, err := cache.NewQdrantBackend(srv.URL, "c", "", 0.50, testDims, 2*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			if hit := b.SearchWithText(cache.OrgScope(orgA), prompt, vec, "gpt-4o"); hit != nil {
				t.Fatalf("qdrant accepted unverified hit (%s): %+v", label, hit)
			}
		})

		t.Run("pinecone/"+label, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				md := map[string]any{"response": string(respJSON)}
				if payloadSig != "" {
					md["cache_entity_sig"] = payloadSig
				}
				writeJSON(w, 200, map[string]any{"matches": []map[string]any{{"score": 0.99, "metadata": md}}})
			}))
			defer srv.Close()
			b, err := cache.NewPineconeBackend(srv.URL, "k", 0.50, testDims, 2*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			if hit := b.SearchWithText(cache.OrgScope(orgA), prompt, vec, "gpt-4o"); hit != nil {
				t.Fatalf("pinecone accepted unverified hit (%s): %+v", label, hit)
			}
		})

		t.Run("weaviate/"+label, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/v1/graphql" {
					item := map[string]any{
						"response_json": string(respJSON),
						"_additional":   map[string]any{"certainty": 0.99},
					}
					if payloadSig != "" {
						item["cache_entity_sig"] = payloadSig
					}
					writeJSON(w, 200, map[string]any{"data": map[string]any{"Get": map[string]any{"AgentccSemanticCache": []map[string]any{item}}}})
					return
				}
				writeJSON(w, 200, map[string]any{})
			}))
			defer srv.Close()
			b, err := cache.NewWeaviateBackend(srv.URL, "", "", 0.50, testDims, 2*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			if hit := b.SearchWithText(cache.OrgScope(orgA), prompt, vec, "gpt-4o"); hit != nil {
				t.Fatalf("weaviate accepted unverified hit (%s): %+v", label, hit)
			}
		})
	}
}
