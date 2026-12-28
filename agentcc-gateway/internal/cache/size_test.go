package cache

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"reflect"
	"runtime"
	"runtime/debug"
	"strings"
	"testing"
	"time"
	"unsafe"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	mib  = 1 << 20
	unit = 100 << 10 // a large reply, for the store tests
)

// The tests of this package run in a zone with daylight saving time. A
// time.Time refers to the zone's table, which is empty in UTC and must not be
// counted as part of an entry.
func init() {
	loc, err := time.LoadLocation("America/New_York")
	if err != nil {
		panic(err)
	}
	time.Local = loc
}

// textResp decodes a reply with n bytes of text, as a provider call does.
func textResp(tb testing.TB, id, n int) *models.ChatCompletionResponse {
	tb.Helper()
	body := fmt.Sprintf(`{"id":"chatcmpl-%d","object":"chat.completion","created":1,"model":"gpt-4o",
		"choices":[{"index":0,"message":{"role":"assistant","content":%q},"finish_reason":"stop"}],
		"usage":{"prompt_tokens":12,"completion_tokens":34,"total_tokens":46,
			"prompt_tokens_details":{"cached_tokens":0},"completion_tokens_details":{"reasoning_tokens":0}},
		"system_fingerprint":"fp_1"}`, id, strings.Repeat("x", n))
	var resp models.ChatCompletionResponse
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		tb.Fatal(err)
	}
	return &resp
}

// memStore is what the two in-memory stores have in common.
type memStore struct {
	set   func(key string, resp *models.ChatCompletionResponse, ttl time.Duration)
	has   func(key string) bool
	len   func() int
	bytes func() int64
}

// eachMemStore runs a test on the exact and the semantic store. The semantic
// one gets a scope for each key, so that a lookup finds that key's entry only.
func eachMemStore(t *testing.T, maxEntries int, maxBytes int64, run func(*testing.T, memStore)) {
	t.Run("exact", func(t *testing.T) {
		s := NewStoreWithMaxBytes(maxEntries, maxBytes)
		run(t, memStore{
			set:   s.Set,
			has:   func(key string) bool { _, ok := s.Get(key); return ok },
			len:   s.Len,
			bytes: func() int64 { return s.bytes },
		})
	})
	t.Run("semantic", func(t *testing.T) {
		s := NewSemanticStoreWithMaxBytes(maxEntries, maxBytes)
		const text = "what is the capital of France"
		run(t, memStore{
			set: func(key string, resp *models.ChatCompletionResponse, ttl time.Duration) {
				s.Set(key, key, text, "m", resp, ttl)
			},
			has:   func(key string) bool { return s.Search(key, text, "m") != nil },
			len:   s.Len,
			bytes: func() int64 { return s.bytes },
		})
	})
}

func TestMemoryStoresEvictByBytes(t *testing.T) {
	const limit = 10 * unit
	eachMemStore(t, 10000, limit, func(t *testing.T, s memStore) {
		for i := range 100 {
			s.set(fmt.Sprint(i), textResp(t, i, unit), time.Minute)
			if got := s.bytes(); got > limit {
				t.Fatalf("after %d replies the store holds %d bytes, limit %d", i+1, got, limit)
			}
			// Used all the time, so never the least recently used.
			if !s.has("0") {
				t.Fatalf("the reply in use was evicted after %d replies", i+1)
			}
		}
		if n := s.len(); n != 9 {
			t.Errorf("%d entries, want the 9 that fit in the limit", n)
		}
		if s.has("50") || !s.has("99") {
			t.Error("want the least recently used evicted and the newest kept")
		}
	})
}

func TestMemoryStoresEvictManyForALargeReply(t *testing.T) {
	eachMemStore(t, 100, 10*unit, func(t *testing.T, s memStore) {
		for i := range 20 {
			s.set(fmt.Sprint(i), textResp(t, i, unit/4), time.Minute)
		}
		s.has("3") // now the most recently used
		s.set("big", textResp(t, 99, 8*unit-unit/4), time.Minute)
		// About 7 small ones fit beside it: the one just read, and the newest.
		kept := 0
		for i := range 20 {
			if s.has(fmt.Sprint(i)) {
				kept++
			} else if i == 3 || i >= 16 {
				t.Errorf("reply %d was evicted before older ones", i)
			}
		}
		if kept < 5 || kept > 9 {
			t.Errorf("%d small replies kept, want about 7", kept)
		}
		if s.has("0") || s.has("4") {
			t.Error("an old reply was kept")
		}
		if !s.has("big") || s.bytes() > 10*unit {
			t.Errorf("big stored %v, %d bytes", s.has("big"), s.bytes())
		}
	})
}

func TestMemoryStoresKeepTheEntryLimit(t *testing.T) {
	eachMemStore(t, 3, 10*unit, func(t *testing.T, s memStore) {
		for i := range 5 {
			s.set(fmt.Sprint(i), textResp(t, i, 100), time.Minute)
		}
		if n := s.len(); n != 3 {
			t.Errorf("%d entries, want 3", n)
		}
	})
}

func TestMemoryStoresReplaceCorrectsTheTotal(t *testing.T) {
	eachMemStore(t, 100, 10*unit, func(t *testing.T, s memStore) {
		s.set("k", textResp(t, 1, 1000), time.Minute)
		small := s.bytes()
		s.set("other", textResp(t, 2, 4*unit), time.Minute)
		withOther := s.bytes()

		s.set("k", textResp(t, 1, 5*unit), time.Minute)
		if grown := s.bytes() - withOther; grown < 5*unit-1000 {
			t.Errorf("a much larger replacement added %d bytes", grown)
		}
		s.set("k", textResp(t, 1, 1000), time.Minute)
		if got := s.bytes(); got != withOther {
			t.Errorf("%d bytes after the first reply is back, want %d", got, withOther)
		}

		// A replacement that needs room evicts others.
		s.set("k", textResp(t, 1, 8*unit), time.Minute)
		if s.has("other") || !s.has("k") || s.bytes() > 10*unit || s.bytes() < small {
			t.Errorf("other kept %v, k kept %v, %d bytes", s.has("other"), s.has("k"), s.bytes())
		}
	})
}

func TestMemoryStoresSkipAReplyLargerThanTheLimit(t *testing.T) {
	eachMemStore(t, 100, unit, func(t *testing.T, s memStore) {
		s.set("a", textResp(t, 1, 1000), time.Minute)
		s.set("b", textResp(t, 2, 1000), time.Minute)
		s.set("big", textResp(t, 3, 2*unit), time.Minute)
		if s.has("big") || !s.has("a") || !s.has("b") {
			t.Errorf("big stored %v, a kept %v, b kept %v", s.has("big"), s.has("a"), s.has("b"))
		}
		// A refresh that no longer fits must not leave the old answer.
		s.set("a", textResp(t, 1, 2*unit), time.Minute)
		if s.has("a") || !s.has("b") {
			t.Errorf("stale a served %v, b kept %v", s.has("a"), s.has("b"))
		}
	})
}

func TestMemoryStoresExpiredEntriesGiveTheirBytesBack(t *testing.T) {
	eachMemStore(t, 100, 10*unit, func(t *testing.T, s memStore) {
		s.set("live", textResp(t, 1, 1000), time.Minute)
		before := s.bytes()
		s.set("old", textResp(t, 2, 5*unit), time.Millisecond)
		time.Sleep(5 * time.Millisecond)
		if s.has("old") {
			t.Fatal("expired entry served")
		}
		// The exact store drops an expired entry when it is read, the semantic
		// one when the next entry is stored.
		s.set("live", textResp(t, 1, 1000), time.Minute)
		if got := s.bytes(); got != before {
			t.Errorf("%d bytes, want %d", got, before)
		}
	})
}

// The limit is for the whole store, so one tenant's reply can take the room of
// another's. It never takes its place: a tenant whose entry went gets a miss.
func TestSemanticStoreByteLimitKeepsTenantsApart(t *testing.T) {
	s := NewSemanticStoreWithMaxBytes(100, 10*unit)
	set := func(scope string, id, n int) { s.Set(scope, "k", "hello", "m", textResp(t, id, n), time.Minute) }
	id := func(scope string) string {
		if resp := s.Search(scope, "hello", "m"); resp != nil {
			return resp.ID
		}
		return ""
	}
	set("org-a", 1, 4*unit)
	set("org-b", 2, 4*unit)
	if a, b := id("org-a"), id("org-b"); a != "chatcmpl-1" || b != "chatcmpl-2" {
		t.Errorf("the same key and text: org-a got %q, org-b got %q", a, b)
	}
	set("org-b", 3, 8*unit) // replaces its own entry, and needs the room of org-a's
	if a, b := id("org-a"), id("org-b"); a != "" || b != "chatcmpl-3" {
		t.Errorf("after the eviction: org-a got %q, want a miss; org-b got %q", a, b)
	}
	set("org-b", 4, 11*unit) // too large to store
	if a, b := id("org-a"), id("org-b"); a != "" || b != "" || s.bytes != 0 {
		t.Errorf("org-a got %q, org-b got %q, %d bytes left", a, b, s.bytes)
	}
}

func TestMemoryStoresWithoutAByteLimit(t *testing.T) {
	eachMemStore(t, 100, 0, func(t *testing.T, s memStore) {
		for i := range 20 {
			s.set(fmt.Sprint(i), textResp(t, i, unit), time.Minute)
		}
		if n := s.len(); n != 20 {
			t.Errorf("%d entries, want all 20", n)
		}
	})
}

func TestResolveMaxBytes(t *testing.T) {
	for _, tc := range []struct {
		name       string
		configured int
		goMemLimit int64
		want       int64
	}{
		{"unset, 2 GiB container", 0, 2 << 30 * 4 / 5, 2 << 30 / 5},
		{"unset, no Go memory limit", 0, math.MaxInt64, 64 * mib},
		{"unset, small Go memory limit", 0, 100 * mib, 64 * mib},
		{"set", 1000, 2 << 30, 1000},
		{"off", -1, 2 << 30, 0},
	} {
		if got := config.CacheMaxBytes(tc.configured, tc.goMemLimit); got != tc.want {
			t.Errorf("%s: %d, want %d", tc.name, got, tc.want)
		}
	}
}

func TestFactoryAppliesMaxSizeBytes(t *testing.T) {
	t.Cleanup(func(limit int64) func() {
		return func() { debug.SetMemoryLimit(limit) }
	}(debug.SetMemoryLimit(800 * mib)))
	for _, tc := range []struct {
		name       string
		configured int
		want       int64
	}{
		{"a quarter of the Go memory limit", 0, 200 * mib},
		{"configured", 5 * mib, 5 * mib},
		{"off", -1, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			exact, err := NewBackend(config.CacheConfig{MaxSizeBytes: tc.configured})
			if err != nil {
				t.Fatal(err)
			}
			if got := exact.(*MemoryBackend).store.maxBytes; got != tc.want {
				t.Errorf("exact store limit %d, want %d", got, tc.want)
			}
			sem, err := NewSemanticBackend(config.SemanticCacheConfig{MaxSizeBytes: tc.configured})
			if err != nil {
				t.Fatal(err)
			}
			if got := sem.(*MemorySemanticBackend).store.maxBytes; got != tc.want {
				t.Errorf("semantic store limit %d, want %d", got, tc.want)
			}
		})
	}
}

// A limit in the wrong unit, 512 for 512 MiB, would store nothing in silence.
func TestStoreLimitWarnsAboutAVerySmallValue(t *testing.T) {
	var log bytes.Buffer
	t.Cleanup(func(l *slog.Logger) func() { return func() { slog.SetDefault(l) } }(slog.Default()))
	slog.SetDefault(slog.New(slog.NewTextHandler(&log, nil)))
	for _, tc := range []struct {
		configured int
		warn       bool
	}{{512, true}, {512 << 10, true}, {mib, false}, {0, false}, {-1, false}} {
		log.Reset()
		storeLimit("cache.max_size_bytes", tc.configured)
		if got := strings.Contains(log.String(), "cache.max_size_bytes"); got != tc.warn {
			t.Errorf("limit %d warned %v, want %v", tc.configured, got, tc.warn)
		}
	}
}

// fill gives every string, byte slice, slice, map and pointer in v a value, n
// bytes for each text, and returns the bytes of text it put in.
func fill(t *testing.T, v reflect.Value, n int) int64 {
	if !v.CanSet() { // unexported
		v = reflect.NewAt(v.Type(), unsafe.Pointer(v.UnsafeAddr())).Elem()
	}
	switch v.Kind() {
	case reflect.String:
		v.SetString(strings.Repeat("s", n))
		return int64(n)
	case reflect.Pointer:
		v.Set(reflect.New(v.Type().Elem()))
		return fill(t, v.Elem(), n)
	case reflect.Slice:
		if v.Type().Elem().Kind() == reflect.Uint8 {
			v.SetBytes(make([]byte, n))
			return int64(n)
		}
		v.Set(reflect.MakeSlice(v.Type(), 1, 1))
		return fill(t, v.Index(0), n)
	case reflect.Struct:
		var sum int64
		for i := range v.NumField() {
			sum += fill(t, v.Field(i), n)
		}
		return sum
	case reflect.Map:
		key, elem := reflect.New(v.Type().Key()).Elem(), reflect.New(v.Type().Elem()).Elem()
		sum := fill(t, key, n) + fill(t, elem, n)
		v.Set(reflect.MakeMap(v.Type()))
		v.SetMapIndex(key, elem)
		return sum
	case reflect.Interface, reflect.Array, reflect.Chan, reflect.Func:
		t.Fatalf("heapSize does not count a %s", v.Type())
	}
	return 0
}

// Every field of a reply is counted: content, tool calls, logprobs, images,
// audio, the raw extra fields, and those added later.
func TestResponseSizeCountsEveryField(t *testing.T) {
	const n = 100_000
	var resp models.ChatCompletionResponse
	texts := fill(t, reflect.ValueOf(&resp).Elem(), n)
	if texts < 25*n {
		t.Fatalf("only %d texts filled", texts/n)
	}
	if got := responseSize(&resp); got < texts || got > texts+n {
		t.Errorf("responseSize = %d, want the %d bytes of text and less than %d more", got, texts, n)
	}
}

// The size is checked against what the heap really grows by.
func TestStoreSizeMatchesTheHeap(t *testing.T) {
	exact := func(count int) (func(int, *models.ChatCompletionResponse), func() int64) {
		s := NewStoreWithMaxBytes(count, 0)
		return func(i int, resp *models.ChatCompletionResponse) {
			s.Set(fmt.Sprintf("%032d", i), resp, time.Hour)
		}, func() int64 { return s.bytes }
	}
	semantic := func(count int) (func(int, *models.ChatCompletionResponse), func() int64) {
		s := NewSemanticStoreWithMaxBytes(count, 0)
		return func(i int, resp *models.ChatCompletionResponse) {
			s.Set(fmt.Sprintf("org-%032d", i), fmt.Sprintf("%032d", i), "hello",
				fmt.Sprintf("m|ctx=%032d", i), resp, time.Hour)
		}, func() int64 { return s.bytes }
	}
	for _, store := range []struct {
		name string
		make func(int) (func(int, *models.ChatCompletionResponse), func() int64)
	}{{"exact", exact}, {"semantic", semantic}} {
		for _, tc := range []struct{ count, text int }{{2000, 0}, {2000, 1000}, {500, 10_000}, {20, mib}} {
			set, counted := store.make(tc.count)
			var before, after runtime.MemStats
			runtime.GC()
			runtime.ReadMemStats(&before)
			for i := range tc.count {
				set(i, textResp(t, i, tc.text))
			}
			runtime.GC()
			runtime.ReadMemStats(&after)
			heap := int64(after.HeapAlloc) - int64(before.HeapAlloc)
			ratio := float64(counted()) / float64(heap)
			t.Logf("%-8s %7d bytes of text: counted %d, heap %d bytes a reply, ratio %.2f",
				store.name, tc.text, counted()/int64(tc.count), heap/int64(tc.count), ratio)
			if ratio < 0.85 || ratio > 1.25 {
				t.Errorf("%s, %d bytes of text: counted %.2f of the heap", store.name, tc.text, ratio)
			}
		}
	}
}

func BenchmarkResponseSize(b *testing.B) {
	resp := textResp(b, 1, mib)
	for b.Loop() {
		responseSize(resp)
	}
}
