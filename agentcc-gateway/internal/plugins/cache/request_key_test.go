package cache

import (
	"encoding/json"
	"net/http"
	"reflect"
	"testing"
	"time"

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
		// The names of such fields are not sent on: the provider gets the same
		// request.
		"HasUnknownMessageFields": leftOut(true),
		// The route the request came in on; the provider gets the same request.
		"TranslatedFrom": leftOut("anthropic"),
		// Counts for a translated request with a schema only
		// (TestCacheKeyOfATranslatedSchema).
		"FormatBefore": leftOut(&models.ResponseFormat{Type: "json_object"}),
		// Set on an attempt's own copy.
		"SchemaAsBefore":   leftOut(true),
		"ToolsAsBefore":    leftOut(true),
		"AsBefore":         leftOut(true),
		"SettingsAsBefore": leftOut(models.AddsSettings),
		// Made from the functions, which count.
		"ToolWords": leftOut(&models.ToolWords{}),
		// Set on the copy that a budget sizes.
		"CountDense": leftOut(true),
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

// The answer to a translated request can have been made without its schema, so no
// chat client with the same schema gets it.
func TestCacheKeyOfATranslatedSchema(t *testing.T) {
	keys := map[string]string{}
	for name, change := range map[string]func(*models.ChatCompletionRequest){
		"a chat client's own":  func(*models.ChatCompletionRequest) {},
		"of a Messages client": func(r *models.ChatCompletionRequest) { r.TranslatedFrom = "anthropic" },
		"of a Gemini client": func(r *models.ChatCompletionRequest) {
			r.TranslatedFrom, r.FormatBefore = "google", &models.ResponseFormat{Type: "json_object"}
		},
		"of a Gemini client, dialect": func(r *models.ChatCompletionRequest) {
			r.TranslatedFrom, r.FormatBefore = "google", &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"schema":{"type":"OBJECT"}}`)}
		},
	} {
		req := makeReq("gpt-4o", "hello")
		req.ResponseFormat = &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"name":"response","schema":{"type":"object"},"strict":false}`)}
		change(req)
		key := BuildCacheKey(cache.NoOrgScope, "default", req)
		if other, taken := keys[key]; taken {
			t.Errorf("the schema %s and %s share a key", name, other)
		}
		keys[key] = name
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
	for _, name := range []string{
		"metadata", "safety_identifier", "prompt_cache_key", "user", "stream", "stream_options",
		"trace_id", "request_id", "x_request_id", "conversation_id", "trace", "tags", "caller_ref", "litellm_metadata",
		"store", "prompt_cache_retention",
	} {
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

// A request that does not marshal has no key, and is not cached: two such
// requests must not meet under one empty key.
func TestRequestWithoutAKeyIsNotCached(t *testing.T) {
	p, store, sem := newTestSemanticPlugin()
	for _, question := range []string{"hello", "goodbye"} {
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Request = makeReq("gpt-4o", question)
		rc.Request.Stop = json.RawMessage(`{not json`)
		rc.Model = "gpt-4o"
		p.ProcessRequest(t.Context(), rc)
		if rc.Flags.CacheHit || rc.Metadata["cache_status"] != "skip" {
			t.Fatalf("%s: hit %t, status %q, want a skip", question, rc.Flags.CacheHit, rc.Metadata["cache_status"])
		}
		rc.Response = makeResp("r")
		p.ProcessResponse(t.Context(), rc)
	}
	if store.Len() != 0 || sem.Len() != 0 {
		t.Errorf("stored %d exact and %d semantic entries, want none", store.Len(), sem.Len())
	}
}

// Entries of older gateways stay in Redis or on disk after an upgrade. Their
// keys, built from a list of fields, are never read.
func TestOldKeyIsNeverRead(t *testing.T) {
	store := cache.NewStore(10)
	p := NewFromStore(store, time.Minute)
	store.Set("cbe262f2fe4850f78463afa53d9882d7", makeResp("old"), time.Minute) // of the request below
	if status, got := ask(p, "", "gpt-4o", "hello"); status != "miss" || got != "" {
		t.Errorf("status %q, response %q, want a miss", status, got)
	}
}

// A text without a letter or a digit asks nothing: only the exact match may
// answer it.
func TestTextWithoutWordsIsNotTextMatched(t *testing.T) {
	for _, text := range []string{"", " ", "  ", "?", "...", " ?! "} {
		p, store, sem := newTestSemanticPlugin()
		prime(t, p, orgA, "gpt-4o", text, "stored")
		if store.Len() != 1 || sem.Len() != 0 {
			t.Errorf("%q: stored %d exact and %d text entries, want 1 and 0", text, store.Len(), sem.Len())
		}
		if status, got := ask(p, orgA, "gpt-4o", text+" "); status != "miss" {
			t.Errorf("%q with a space more: %q %q, want a miss", text, status, got)
		}
		if status, _ := ask(p, orgA, "gpt-4o", text); status != "hit_exact" {
			t.Errorf("%q again: %q, want hit_exact", text, status)
		}
	}
}

// An answer to a call whose output limit the gateway lowered is stored by
// neither match, nor under the caller's own key.
func TestCutAnswerWithALoweredLimitIsNotStored(t *testing.T) {
	for _, tc := range []struct {
		lowered             string // the field
		ownKey              string
		finish              []string // of each choice
		wantExact, wantText int
	}{
		{"max_tokens", "", []string{"length"}, 0, 0}, {"", "", []string{"length"}, 1, 1},
		{"max_tokens", "mine", []string{"length"}, 0, 0}, {"", "mine", []string{"length"}, 1, 0},
		{"max_tokens", "", []string{"stop"}, 1, 1}, {"max_tokens", "mine", []string{"stop"}, 1, 0},
		{"max_completion_tokens", "", []string{"length"}, 0, 0},
		{"max_tokens", "", []string{"stop", "length"}, 0, 0}, {"max_tokens", "", []string{"stop", "stop"}, 1, 1},
		// The Gemini adapter reports tool_calls for a cut answer too.
		{"max_tokens", "", []string{"tool_calls"}, 0, 0}, {"", "", []string{"tool_calls"}, 1, 1},
		{"max_tokens", "", []string{""}, 0, 0}, {"max_tokens", "", nil, 0, 0},
	} {
		p, store, sem := newTestSemanticPlugin()
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Request = makeReq("gpt-4o", "hello")
		rc.Model = "gpt-4o"
		if tc.ownKey != "" {
			rc.RequestHeaders = http.Header{"X-Agentcc-Cache-Key": {tc.ownKey}}
		}
		if tc.lowered == "max_completion_tokens" {
			rc.Request.MaxCompletionTokens = ptr(2000)
		}
		p.ProcessRequest(t.Context(), rc)
		switch tc.lowered {
		case "max_tokens":
			rc.Request.MaxTokens = ptr(300)
		case "max_completion_tokens":
			rc.Request.MaxCompletionTokens = ptr(300)
		}
		rc.Response = makeResp("r")
		choice := rc.Response.Choices[0]
		rc.Response.Choices = nil
		for _, choice.FinishReason = range tc.finish {
			rc.Response.Choices = append(rc.Response.Choices, choice)
		}
		p.ProcessResponse(t.Context(), rc)
		if store.Len() != tc.wantExact || sem.Len() != tc.wantText {
			t.Errorf("%+v: stored %d exact and %d text entries", tc, store.Len(), sem.Len())
		}
	}
}

func TestFallbackWithoutCallerOutputLimitDoesNotCacheCutAnswer(t *testing.T) {
	for _, tc := range []struct {
		name      string
		callerMax *int
		finish    string
		wantStore int
	}{
		{"fallback cut with no caller limit", nil, "length", 0},
		{"fallback early eof with no caller limit", nil, "", 0},
		{"fallback completed with no caller limit", nil, "stop", 1},
		{"fallback cut with explicit caller limit", ptr(100), "length", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, store, sem := newTestSemanticPlugin()
			rc := models.AcquireRequestContext()
			t.Cleanup(rc.Release)
			rc.Request = makeReq("gpt-4o", "hello")
			rc.Request.MaxTokens = tc.callerMax
			rc.Model = "gpt-4o"
			p.ProcessRequest(t.Context(), rc)

			rc.Flags.FallbackUsed = true
			rc.Provider = "anthropic"
			rc.Response = makeResp("r")
			rc.Response.Choices[0].FinishReason = tc.finish
			p.ProcessResponse(t.Context(), rc)

			if store.Len() != tc.wantStore || sem.Len() != tc.wantStore {
				t.Fatalf("stored %d exact and %d semantic entries, want %d", store.Len(), sem.Len(), tc.wantStore)
			}

			rc2 := models.AcquireRequestContext()
			t.Cleanup(rc2.Release)
			rc2.Request = makeReq("gpt-4o", "hello")
			rc2.Request.MaxTokens = tc.callerMax
			rc2.Model = "gpt-4o"
			p.ProcessRequest(t.Context(), rc2)
			if wantHit := tc.wantStore > 0; rc2.Flags.CacheHit != wantHit {
				t.Fatalf("second request CacheHit = %v, want %v", rc2.Flags.CacheHit, wantHit)
			}
		})
	}
}

// As TestCacheKeyDecidesEveryRequestField, for the routing options that the
// gateway takes out of the request: a new one needs a decision here.
func TestCacheKeyDecidesEveryRoutingOption(t *testing.T) {
	inKey := func(v any) requestField { return requestField{v, true} }
	leftOut := func(v any) requestField { return requestField{v, false} }
	fields := map[string]requestField{
		"Provider":       inKey(&models.ProviderPrefs{Only: []string{"a"}}),
		"Models":         inKey([]string{"gpt-4o-mini"}),
		"Route":          inKey("fallback"),
		"Plugins":        inKey(json.RawMessage(`[{"id":"web"}]`)),
		"Transforms":     inKey(json.RawMessage(`["middle-out"]`)),
		"FallbackPolicy": inKey(&models.RequestFallbackPolicy{Disabled: true}),

		// Labels of the call: tags and a session.
		"Gateway":   leftOut(&models.GatewayOptions{Tags: []string{"a"}}),
		"SessionID": leftOut("s"),
		// Refused before the cache (reqopts.CheckSupported).
		"Preset":  leftOut("p"),
		"Caching": leftOut(json.RawMessage(`{}`)),
		// The organization's policy, the same for all its requests, with the
		// caller's own part of it from Provider.
		"Effective": leftOut(models.EffectiveDataPolicy{ZDR: true}),
		// Of native routes, which are not cached.
		"ComputerUse":        leftOut(models.ComputerUseRequirement{Required: true}),
		"ComputerUseBinding": leftOut(models.NativeRouteBinding{ProviderID: "a"}),
	}
	key := func(rc *models.RequestContext) string { return namespaceWithRouting("default", rc) }
	typ := reflect.TypeOf(models.RoutingOptions{})
	for i := range typ.NumField() {
		name := typ.Field(i).Name
		field, ok := fields[name]
		if !ok {
			t.Errorf("routing option %s is new: decide here whether it is part of the cache key", name)
			continue
		}
		delete(fields, name)
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		reflect.ValueOf(&rc.Routing).Elem().Field(i).Set(reflect.ValueOf(field.value))
		if changed := key(rc) != "default"; changed != field.inKey {
			t.Errorf("routing option %s: changes the key = %t, want %t", name, changed, field.inKey)
		}
	}
	for name := range fields {
		t.Errorf("%s is not a routing option", name)
	}
}
