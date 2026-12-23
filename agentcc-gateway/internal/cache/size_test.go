package cache

import (
	"encoding/json"
	"fmt"
	"math"
	"reflect"
	"runtime"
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
		s := NewSemanticStoreWithMaxBytes(0.9, 64, maxEntries, maxBytes)
		vec := Vectorize("what is the capital of France", 64)
		run(t, memStore{
			set: func(key string, resp *models.ChatCompletionResponse, ttl time.Duration) {
				s.Set(key, key, vec, "m", resp, ttl)
			},
			has:   func(key string) bool { return s.Search(key, vec, "m") != nil },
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
		if got := resolveMaxBytes(tc.configured, tc.goMemLimit); got != tc.want {
			t.Errorf("%s: %d, want %d", tc.name, got, tc.want)
		}
	}
}

func TestFactoryAppliesMaxSizeBytes(t *testing.T) {
	exact, err := NewBackend(config.CacheConfig{MaxSizeBytes: 5})
	if err != nil {
		t.Fatal(err)
	}
	if got := exact.(*MemoryBackend).store.maxBytes; got != 5 {
		t.Errorf("exact store limit %d, want 5", got)
	}
	exact, err = NewBackend(config.CacheConfig{})
	if err != nil {
		t.Fatal(err)
	}
	if got := exact.(*MemoryBackend).store.maxBytes; got < 64*mib {
		t.Errorf("exact store default limit %d, want at least 64 MiB", got)
	}
	sem, err := NewSemanticBackend(config.SemanticCacheConfig{MaxSizeBytes: 7})
	if err != nil {
		t.Fatal(err)
	}
	if got := sem.(*MemorySemanticBackend).store.maxBytes; got != 7 {
		t.Errorf("semantic store limit %d, want 7", got)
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
	for _, tc := range []struct{ count, text int }{{2000, 0}, {2000, 1000}, {500, 10_000}, {20, mib}} {
		s := NewStoreWithMaxBytes(tc.count, 0)
		var before, after runtime.MemStats
		runtime.GC()
		runtime.ReadMemStats(&before)
		for i := range tc.count {
			s.Set(fmt.Sprintf("%032d", i), textResp(t, i, tc.text), time.Hour)
		}
		runtime.GC()
		runtime.ReadMemStats(&after)
		heap := int64(after.HeapAlloc) - int64(before.HeapAlloc)
		ratio := float64(s.bytes) / float64(heap)
		t.Logf("%7d bytes of text: counted %d, heap %d bytes a reply, ratio %.2f",
			tc.text, s.bytes/int64(tc.count), heap/int64(tc.count), ratio)
		if ratio < 0.85 || ratio > 1.25 {
			t.Errorf("%d bytes of text: counted %.2f of the heap", tc.text, ratio)
		}
		runtime.KeepAlive(s)
	}
}

func BenchmarkResponseSize(b *testing.B) {
	resp := textResp(b, 1, mib)
	for b.Loop() {
		responseSize(resp)
	}
}
