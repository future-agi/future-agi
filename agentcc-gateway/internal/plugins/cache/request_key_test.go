package cache

import (
	"encoding/json"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func ptr[T any](v T) *T { return &v }

// Every field of the request has a line here that says whether it is part of
// the cache key. A new field fails this test until somebody decides. Only a
// field that cannot change the answer may be left out.
func TestCacheKeyDecidesEveryRequestField(t *testing.T) {
	inKey := func(v any) requestField { return requestField{v, true} }
	leftOut := func(v any) requestField { return requestField{v, false} }
	fields := map[string]requestField{
		"Model":               inKey("gpt-4o-mini"),
		"Messages":            inKey([]models.Message{textMsg("user", "another question")}),
		"Temperature":         inKey(ptr(0.3)),
		"TopP":                inKey(ptr(0.4)),
		"N":                   inKey(ptr(2)),
		"Stop":                inKey(json.RawMessage(`["END"]`)),
		"MaxTokens":           inKey(ptr(50)),
		"MaxCompletionTokens": inKey(ptr(50)),
		"PresencePenalty":     inKey(ptr(0.5)),
		"FrequencyPenalty":    inKey(ptr(0.5)),
		"LogitBias":           inKey(map[string]int{"50256": -100}),
		"Logprobs":            inKey(ptr(true)),
		"TopLogprobs":         inKey(ptr(3)),
		"Seed":                inKey(ptr(7)),
		"Tools":               inKey([]models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup"}}}),
		"ToolChoice":          inKey(json.RawMessage(`"none"`)),
		"ParallelToolCalls":   inKey(ptr(false)),
		"ResponseFormat":      inKey(&models.ResponseFormat{Type: "json_object"}),
		"ServiceTier":         inKey("flex"),
		"Modalities":          inKey([]string{"text", "audio"}),
		"Audio":               inKey(&models.AudioConfig{Voice: "alloy", Format: "wav"}),
		// Every field without a place in the struct, so also the ones the
		// gateway does not know.
		"Extra": inKey(map[string]json.RawMessage{"new_provider_setting": json.RawMessage(`1`)}),

		// How the answer is sent, not what it says.
		"Stream":        leftOut(true),
		"StreamOptions": leftOut(&models.StreamOptions{IncludeUsage: true}),
		// Names the caller's end user.
		"User": leftOut("user-1"),
		// The route the request came in on; the provider gets the same request.
		"TranslatedFrom": leftOut("anthropic"),
	}

	base := BuildCacheKey(cache.NoOrgScope, "default", makeReq("gpt-4o", "hello"))
	typ := reflect.TypeOf(models.ChatCompletionRequest{})
	for i := range typ.NumField() {
		name := typ.Field(i).Name
		field, ok := fields[name]
		if !ok {
			t.Errorf("request field %s is new: decide here whether it is part of the cache key", name)
			continue
		}
		delete(fields, name)
		req := makeReq("gpt-4o", "hello")
		reflect.ValueOf(req).Elem().Field(i).Set(reflect.ValueOf(field.value))
		if changed := BuildCacheKey(cache.NoOrgScope, "default", req) != base; changed != field.inKey {
			t.Errorf("request field %s: changes the key = %t, want %t", name, changed, field.inKey)
		}
	}
	for name := range fields {
		t.Errorf("%s is not a request field", name)
	}
}

type requestField struct {
	value any
	inKey bool
}

func TestCacheKeyOfExtraFields(t *testing.T) {
	key := func(extra map[string]json.RawMessage) string {
		req := makeReq("gpt-4o", "hello")
		req.Extra = extra
		return BuildCacheKey(cache.NoOrgScope, "default", req)
	}
	base := key(nil)
	for _, name := range []string{"metadata", "safety_identifier", "prompt_cache_key", "user", "stream", "stream_options"} {
		extra := map[string]json.RawMessage{name: json.RawMessage(`"x"`)}
		if key(extra) != base {
			t.Errorf("%s changes the key", name)
		}
		if len(extra) != 1 {
			t.Errorf("%s was removed from the request itself", name)
		}
	}
	// An extra field is not the known field of the same name.
	known := makeReq("gpt-4o", "hello")
	known.Seed = ptr(7)
	if key(map[string]json.RawMessage{"seed": json.RawMessage(`7`)}) == BuildCacheKey(cache.NoOrgScope, "default", known) {
		t.Error("an extra field shares the key of a known one")
	}
	if key(map[string]json.RawMessage{"top_k": json.RawMessage(`1`)}) == key(map[string]json.RawMessage{"top_k": json.RawMessage(`2`)}) {
		t.Error("two values of an extra field share a key")
	}
}

// A namespace is caller input: it must not be able to spell another
// partition's key.
func TestCacheKeyKeepsTheNamespaceApart(t *testing.T) {
	req := makeReq("gpt-4o", "hello")
	if BuildCacheKey("a", "b|c", req) == BuildCacheKey("a|b", "c", req) || BuildCacheKey("a", "", req) == BuildCacheKey("a", "|", req) {
		t.Error("two partitions share a key")
	}
}

// A request that does not marshal has no key, and is not cached.
func TestRequestWithoutAKeyIsNotCached(t *testing.T) {
	p, store, sem := newTestSemanticPlugin()
	for range 2 {
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Request = makeReq("gpt-4o", "hello")
		rc.Request.Stop = json.RawMessage(`{not json`)
		rc.Model = "gpt-4o"
		p.ProcessRequest(t.Context(), rc)
		if rc.Flags.CacheHit || rc.Metadata["cache_status"] != "skip" {
			t.Fatalf("hit %t, status %q, want a skip", rc.Flags.CacheHit, rc.Metadata["cache_status"])
		}
		rc.Response = makeResp("r")
		p.ProcessResponse(t.Context(), rc)
	}
	if store.Len() != 0 || sem.Len() != 0 {
		t.Errorf("stored %d exact and %d semantic entries, want none", store.Len(), sem.Len())
	}
}
