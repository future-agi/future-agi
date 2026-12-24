package server

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"sort"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
	geminitrans "github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

func TestParseMetadataHeader(t *testing.T) {
	tests := []struct {
		name       string
		header     string
		wantMeta   map[string]string
		wantCustom []string
	}{
		{
			name:       "caller keys are stored and recorded",
			header:     `{"profile_id":"milestone-p1","business_id":"biz-42"}`,
			wantMeta:   map[string]string{"profile_id": "milestone-p1", "business_id": "biz-42"},
			wantCustom: []string{"business_id", "profile_id"},
		},
		{
			name:       "reserved keys are rejected, not recorded",
			header:     `{"cost":"0","org_id":"evil","auth_key_id":"evil","client_ip":"1.2.3.4","tenant":"ok"}`,
			wantMeta:   map[string]string{"tenant": "ok"},
			wantCustom: []string{"tenant"},
		},
		{
			// The budget plugin reads rbac_team as the key's team when the key
			// has none, and nothing overwrites it where RBAC is off.
			name:       "rbac keys are rejected, not recorded",
			header:     `{"rbac_team":"engineering","RBAC_ROLE":"admin","tenant":"ok"}`,
			wantMeta:   map[string]string{"tenant": "ok"},
			wantCustom: []string{"tenant"},
		},
		{
			name:       "malformed json is flagged, not recorded",
			header:     `not json`,
			wantMeta:   map[string]string{metadataErrorKey: "x-agentcc-metadata is not a JSON object"},
			wantCustom: nil,
		},
		{
			// Strict string-only decoding threw the whole object away over one
			// numeric value, losing every dimension the caller sent.
			name:       "non-string values keep their JSON text",
			header:     `{"depth":3,"beta":true,"tenant":"ok"}`,
			wantMeta:   map[string]string{"depth": "3", "beta": "true", "tenant": "ok"},
			wantCustom: []string{"beta", "depth", "tenant"},
		},
		{
			name:       "a non-object body is flagged, not recorded",
			header:     `["a","b"]`,
			wantMeta:   map[string]string{metadataErrorKey: "x-agentcc-metadata is not a JSON object"},
			wantCustom: nil,
		},
		{
			name:       "null is flagged, not recorded",
			header:     `null`,
			wantMeta:   map[string]string{metadataErrorKey: "x-agentcc-metadata is not a JSON object"},
			wantCustom: nil,
		},
		{
			name:       "a caller cannot set the flag itself",
			header:     `{"metadata_error":"forged","tenant":"ok"}`,
			wantMeta:   map[string]string{"tenant": "ok"},
			wantCustom: []string{"tenant"},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			rc := &models.RequestContext{Metadata: map[string]string{}}
			parseMetadataHeader(tt.header, rc)

			if len(rc.Metadata) != len(tt.wantMeta) {
				t.Fatalf("Metadata = %v, want %v", rc.Metadata, tt.wantMeta)
			}
			for k, v := range tt.wantMeta {
				if rc.Metadata[k] != v {
					t.Errorf("Metadata[%q] = %q, want %q", k, rc.Metadata[k], v)
				}
			}

			got := append([]string(nil), rc.CustomMetadataKeys...)
			sort.Strings(got)
			if len(got) != len(tt.wantCustom) {
				t.Fatalf("CustomMetadataKeys = %v, want %v", got, tt.wantCustom)
			}
			for i, k := range tt.wantCustom {
				if got[i] != k {
					t.Errorf("CustomMetadataKeys[%d] = %q, want %q", i, got[i], k)
				}
			}
		})
	}
}

// A blocked key must not become a telemetry dimension either — CustomMetadataKeys
// is what the OTel plugin exports, so recording one would re-open the injection
// the blocklist exists to prevent.
func TestParseMetadataHeaderDoesNotRecordBlockedKeys(t *testing.T) {
	rc := &models.RequestContext{Metadata: map[string]string{"cost": "0.5"}}
	parseMetadataHeader(`{"cost":"0.0"}`, rc)

	if rc.Metadata["cost"] != "0.5" {
		t.Errorf("caller overwrote a plugin-owned key: cost = %q", rc.Metadata["cost"])
	}
	if len(rc.CustomMetadataKeys) != 0 {
		t.Errorf("CustomMetadataKeys = %v, want empty", rc.CustomMetadataKeys)
	}
}

// The gateway's stand-in for span.SetAttribute() has two channels. Both must
// land on the same context, and the header must win: it is set by the calling
// infrastructure, which the payload it forwards should not be able to override.
func TestApplyCallerMetadata(t *testing.T) {
	tests := []struct {
		name     string
		header   string
		body     string
		wantMeta map[string]string
	}{
		{
			name:     "header only",
			header:   `{"tenant":"acme"}`,
			wantMeta: map[string]string{"tenant": "acme"},
		},
		{
			name:     "body metadata field only",
			body:     `{"tenant":"acme"}`,
			wantMeta: map[string]string{"tenant": "acme"},
		},
		{
			name:     "both channels merge",
			header:   `{"tenant":"acme"}`,
			body:     `{"workflow":"auto-reply"}`,
			wantMeta: map[string]string{"tenant": "acme", "workflow": "auto-reply"},
		},
		{
			name:     "header wins on conflict",
			header:   `{"tenant":"acme"}`,
			body:     `{"tenant":"spoofed"}`,
			wantMeta: map[string]string{"tenant": "acme"},
		},
		{
			name:     "body cannot set a reserved key either",
			body:     `{"org_id":"evil","tenant":"acme"}`,
			wantMeta: map[string]string{"tenant": "acme"},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			if tt.header != "" {
				r.Header.Set("x-agentcc-metadata", tt.header)
			}
			var body json.RawMessage
			if tt.body != "" {
				body = json.RawMessage(tt.body)
			}

			rc := &models.RequestContext{Metadata: map[string]string{}}
			applyCallerMetadata(rc, r, body)

			if len(rc.Metadata) != len(tt.wantMeta) {
				t.Fatalf("Metadata = %v, want %v", rc.Metadata, tt.wantMeta)
			}
			for k, v := range tt.wantMeta {
				if rc.Metadata[k] != v {
					t.Errorf("Metadata[%q] = %q, want %q", k, rc.Metadata[k], v)
				}
			}
		})
	}
}

// A key set by both channels must be recorded once, or it counts twice against
// the export cap and appears twice while the blob is built.
func TestApplyCallerMetadataRecordsEachKeyOnce(t *testing.T) {
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	r.Header.Set("x-agentcc-metadata", `{"tenant":"acme"}`)

	rc := &models.RequestContext{Metadata: map[string]string{}}
	applyCallerMetadata(rc, r, json.RawMessage(`{"tenant":"spoofed"}`))

	if len(rc.CustomMetadataKeys) != 1 {
		t.Errorf("CustomMetadataKeys = %v, want one entry", rc.CustomMetadataKeys)
	}
}

// userId and labelId are the caller's own tags, as user_id is. Each lands
// under the caller's spelling, which the request log, the span and routing
// rules read; a property header's name arrives in lower case.
func TestCallerUserIDAndLabelIDMetadataLand(t *testing.T) {
	tests := []struct {
		name    string
		headers map[string]string
		body    string
		want    map[string]string
	}{
		{
			name: "body",
			body: `{"userId":"u_123","labelId":"vip"}`,
			want: map[string]string{"userId": "u_123", "labelId": "vip"},
		},
		{
			name:    "metadata header",
			headers: map[string]string{"x-agentcc-metadata": `{"userId":"u_123","labelId":"vip"}`},
			want:    map[string]string{"userId": "u_123", "labelId": "vip"},
		},
		{
			name:    "property headers",
			headers: map[string]string{"x-agentcc-property-userId": "u_123", "x-agentcc-property-labelId": "vip"},
			want:    map[string]string{"userid": "u_123", "labelid": "vip"},
		},
		{
			name:    "header wins over the body",
			headers: map[string]string{"x-agentcc-metadata": `{"userId":"u_123"}`},
			body:    `{"userId":"u_456","labelId":"vip"}`,
			want:    map[string]string{"userId": "u_123", "labelId": "vip"},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			for k, v := range tt.headers {
				r.Header.Set(k, v)
			}
			rc := &models.RequestContext{Metadata: map[string]string{}}
			// The request-id middleware folds the property headers into
			// x-agentcc-metadata before any handler reads it.
			middleware.RequestID(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				applyCallerMetadata(rc, r, json.RawMessage(tt.body))
			})).ServeHTTP(httptest.NewRecorder(), r)

			if !maps.Equal(rc.Metadata, tt.want) {
				t.Errorf("Metadata = %v, want %v", rc.Metadata, tt.want)
			}
			got := slices.Sorted(slices.Values(rc.CustomMetadataKeys))
			if want := slices.Sorted(maps.Keys(tt.want)); !slices.Equal(got, want) {
				t.Errorf("CustomMetadataKeys = %v, want %v", got, want)
			}
		})
	}
}

// Body fields the request struct has no field for. Not exotic: every OpenAI
// parameter newer than the `known` list in UnmarshalJSON arrives this way.
func TestApplyCallerExtras(t *testing.T) {
	tests := []struct {
		name        string
		body        string
		wantExtras  map[string]any
		wantDropped int
	}{
		{
			name:       "scalars keep their types",
			body:       `{"reasoning_effort":"high","parallel_tool_calls":true,"routing_weight":3,"threshold":0.75}`,
			wantExtras: map[string]any{"reasoning_effort": "high", "routing_weight": int64(3), "threshold": 0.75},
		},
		{
			name:        "nested objects and arrays are skipped, not stringified",
			body:        `{"routing_hint":{"pool":"east"},"tags":["a","b"],"nothing":null,"ok":"yes"}`,
			wantExtras:  map[string]any{"ok": "yes"},
			wantDropped: 3,
		},
		{
			// metadata is the curated dimension channel; it has its own path.
			name:       "metadata is not duplicated into extras",
			body:       `{"metadata":{"tenant":"acme"},"store":false}`,
			wantExtras: map[string]any{"store": false},
		},
		{
			name:        "credential-shaped keys are dropped",
			body:        `{"vertex_credentials":"blob","x_auth_token":"t","upstream_secret":"s","store":true}`,
			wantExtras:  map[string]any{"store": true},
			wantDropped: 3,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(tt.body), &req); err != nil {
				t.Fatalf("unmarshal: %v", err)
			}

			rc := &models.RequestContext{Metadata: map[string]string{}}
			applyCallerExtras(rc, req.Extra)

			if len(rc.CallerExtras) != len(tt.wantExtras) {
				t.Fatalf("CallerExtras = %v, want %v", rc.CallerExtras, tt.wantExtras)
			}
			for k, v := range tt.wantExtras {
				if rc.CallerExtras[k] != v {
					t.Errorf("CallerExtras[%q] = %#v, want %#v", k, rc.CallerExtras[k], v)
				}
			}
			if rc.CallerExtrasDropped != tt.wantDropped {
				t.Errorf("CallerExtrasDropped = %d, want %d", rc.CallerExtrasDropped, tt.wantDropped)
			}
		})
	}
}

// Guards the claim that decides the default: these are ordinary OpenAI
// parameters, not exotic passthrough, and the request struct has no field for
// any of them. If one is ever promoted to a real field, this test says so.
func TestModernOpenAIParamsLandInExtra(t *testing.T) {
	var req models.ChatCompletionRequest
	body := `{"model":"gpt-4o","messages":[],"reasoning_effort":"high",
	          "parallel_tool_calls":true,"store":true,"web_search_options":1}`
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}

	if req.ParallelToolCalls == nil || !*req.ParallelToolCalls {
		t.Errorf("parallel_tool_calls was not unmarshaled into ParallelToolCalls field")
	}
	for _, k := range []string{"reasoning_effort", "store", "web_search_options"} {
		if _, ok := req.Extra[k]; !ok {
			t.Errorf("%q is no longer captured in Extra — give it a body-attribute path of its own", k)
		}
	}
}

// The reserved-key list is a prefix match, and both halves of the cost family
// were wrong: "cost" as a prefix swallowed ordinary business dimensions, while
// "credit_" missed the keys the credits plugin actually writes.
func TestIsBlockedMetadataKeyCostFamily(t *testing.T) {
	blocked := []string{
		"cost", "cost_source", "cost_SOURCE",
		"credits_used", "credits_remaining", "credit_balance",
		"budget_remaining", "ratelimit_limit", "org_id", "authorization",
		"rbac_team", "rbac_role",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but plugins own it", k)
		}
	}

	allowed := []string{"cost_center", "cost_code", "costing_model", "customer_id"}
	for _, k := range allowed {
		if isBlockedMetadataKey(k) {
			t.Errorf("%q is a caller dimension and must not be reserved", k)
		}
	}
}

func TestIsBlockedMetadataKeyAccountPoolFamily(t *testing.T) {
	blocked := []string{
		"account_pool_id",
		"account_pool_scope",
		"account_pool_label",
		"ACCOUNT_POOL_ID",
		"Account_Pool_Provider",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q must be blocked so callers cannot forge account-pool attribution", k)
		}
	}

	header, err := json.Marshal(map[string]string{
		"account_pool_id":    "acc_forged",
		"account_pool_scope": "workspace",
		"customer_tag":       "keep-me",
	})
	if err != nil {
		t.Fatalf("marshal metadata header: %v", err)
	}
	rc := &models.RequestContext{Metadata: map[string]string{}}
	parseMetadataHeader(string(header), rc)
	if _, exists := rc.Metadata["account_pool_id"]; exists {
		t.Fatalf("account_pool_id leaked through parseMetadataHeader: %#v", rc.Metadata)
	}
	if _, exists := rc.Metadata["account_pool_scope"]; exists {
		t.Fatalf("account_pool_scope leaked through parseMetadataHeader: %#v", rc.Metadata)
	}
	if rc.Metadata["customer_tag"] != "keep-me" {
		t.Fatalf("ordinary caller metadata dropped: %#v", rc.Metadata)
	}
}

// The video family is an exact list too: the keys the video lifecycle and the
// budget and cost plugins hand each other are reserved, and nothing else that
// merely starts with video_.
func TestIsBlockedMetadataKeyVideoFamily(t *testing.T) {
	blocked := []string{
		"video_id", "video_settlement", "video_cost_usd", "video_global_scopes", "video_wire",
		"VIDEO_SETTLEMENT", "Video_Cost_USD",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but the server owns it", k)
		}
	}

	allowed := []string{"video_title", "video_campaign", "video_ids", "videos", "video"}
	for _, k := range allowed {
		if isBlockedMetadataKey(k) {
			t.Errorf("%q is a caller dimension and must not be reserved", k)
		}
	}
}

// A caller cannot set a server-owned video key in any case, and the business
// dimension sent beside it is still stored and recorded as the caller's.
func TestParseMetadataHeaderDropsServerOwnedVideoKeys(t *testing.T) {
	for _, key := range []string{"video_id", "video_settlement", "video_cost_usd", "video_global_scopes", "video_wire"} {
		for _, variant := range []string{key, strings.ToUpper(key), strings.ToUpper(key[:1]) + key[1:]} {
			t.Run(variant, func(t *testing.T) {
				header, err := json.Marshal(map[string]string{variant: "direct", "video_title": "launch"})
				if err != nil {
					t.Fatalf("marshal header: %v", err)
				}
				rc := &models.RequestContext{Metadata: map[string]string{}}
				parseMetadataHeader(string(header), rc)

				if len(rc.Metadata) != 1 || rc.Metadata["video_title"] != "launch" {
					t.Errorf("Metadata = %v, want only video_title=launch", rc.Metadata)
				}
				if len(rc.CustomMetadataKeys) != 1 || rc.CustomMetadataKeys[0] != "video_title" {
					t.Errorf("CustomMetadataKeys = %v, want [video_title]", rc.CustomMetadataKeys)
				}
			})
		}
	}
}

// The keys that decide which team a request is charged to and what it costs
// belong to the server: the RBAC plugin's rbac_ family, the access-group alias
// a request resolved, and the usage the server measures. Neighbouring names
// stay caller dimensions.
func TestIsBlockedMetadataKeySpendFamilies(t *testing.T) {
	blocked := []string{
		"rbac_team", "rbac_role", "RBAC_TEAM", "Rbac_Role",
		"model_alias", "MODEL_ALIAS",
		"audio_seconds", "input_characters", "Audio_Seconds",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but the server owns it", k)
		}
	}

	allowed := []string{"rbac", "team", "role", "model", "model_version", "model_aliases", "audio_language", "input_source"}
	for _, k := range allowed {
		if isBlockedMetadataKey(k) {
			t.Errorf("%q is a caller dimension and must not be reserved", k)
		}
	}
}

// A caller cannot set those keys through either metadata channel, and the
// business dimension sent beside them is still stored as the caller's.
func TestCallerMetadataDropsServerOwnedSpendKeys(t *testing.T) {
	const raw = `{"rbac_team":"finance","rbac_role":"admin","model_alias":"discount-gpt-4o","audio_seconds":"0.1","input_characters":"1","workflow":"billing"}`
	for _, source := range []string{"header", "body"} {
		t.Run(source, func(t *testing.T) {
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			var body json.RawMessage
			if source == "header" {
				r.Header.Set("x-agentcc-metadata", raw)
			} else {
				body = json.RawMessage(raw)
			}
			rc := &models.RequestContext{Metadata: map[string]string{}}
			applyCallerMetadata(rc, r, body)

			if len(rc.Metadata) != 1 || rc.Metadata["workflow"] != "billing" {
				t.Errorf("Metadata = %v, want only workflow=billing", rc.Metadata)
			}
			if len(rc.CustomMetadataKeys) != 1 || rc.CustomMetadataKeys[0] != "workflow" {
				t.Errorf("CustomMetadataKeys = %v, want [workflow]", rc.CustomMetadataKeys)
			}
		})
	}
}

// The Anthropic and Gemini endpoints never unmarshal the body into a canonical
// struct on their native pass-through path, so extras are read from the raw
// bytes against each dialect's own field set.
func TestApplyCallerExtrasFromBody(t *testing.T) {
	tests := []struct {
		name       string
		body       string
		known      map[string]struct{}
		wantExtras map[string]any
	}{
		{
			name: "anthropic spec fields are not reported as caller additions",
			body: `{"model":"claude-3","messages":[],"max_tokens":100,"top_k":5,
			        "thinking":{"type":"enabled"},"stop_sequences":["x"],
			        "tenant":"acme","routing_weight":3}`,
			known:      anthropictrans.KnownRequestFields(),
			wantExtras: map[string]any{"tenant": "acme", "routing_weight": int64(3)},
		},
		{
			name: "gemini spec fields are not reported as caller additions",
			body: `{"contents":[],"generationConfig":{"temperature":1},
			        "safetySettings":[],"cachedContent":"c","systemInstruction":{},
			        "tenant":"acme","beta_flag":true}`,
			known:      geminitrans.KnownRequestFields(),
			wantExtras: map[string]any{"tenant": "acme", "beta_flag": true},
		},
		{
			name:       "a malformed body is ignored",
			body:       `not json`,
			known:      anthropictrans.KnownRequestFields(),
			wantExtras: map[string]any{},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			rc := &models.RequestContext{Metadata: map[string]string{}}
			applyCallerExtrasFromBody(rc, []byte(tt.body), tt.known)

			if len(rc.CallerExtras) != len(tt.wantExtras) {
				t.Fatalf("CallerExtras = %v, want %v", rc.CallerExtras, tt.wantExtras)
			}
			for k, v := range tt.wantExtras {
				if rc.CallerExtras[k] != v {
					t.Errorf("CallerExtras[%q] = %#v, want %#v", k, rc.CallerExtras[k], v)
				}
			}
		})
	}
}

// The field sets come from the structs themselves, so adding a field to a
// dialect's request type cannot silently start reporting it as caller data.
func TestKnownRequestFieldsCoverEachDialect(t *testing.T) {
	anth := anthropictrans.KnownRequestFields()
	for _, f := range []string{"model", "messages", "max_tokens", "system", "tools",
		"tool_choice", "stream", "temperature", "top_p", "top_k", "stop_sequences",
		"thinking", "metadata"} {
		if _, ok := anth[f]; !ok {
			t.Errorf("anthropic field %q missing from KnownRequestFields", f)
		}
	}

	gem := geminitrans.KnownRequestFields()
	for _, f := range []string{"contents", "systemInstruction", "system_instruction", "generationConfig",
		"tools", "toolConfig", "safetySettings", "cachedContent"} {
		if _, ok := gem[f]; !ok {
			t.Errorf("gemini field %q missing from KnownRequestFields", f)
		}
	}
}

// The credential filter over-blocks on purpose — a missing attribute costs
// nothing, a leaked one costs a lot — but it must not swallow ordinary words
// that merely start the same way.
func TestIsCredentialShapedKey(t *testing.T) {
	dropped := []string{
		"vertex_credentials", "api_key", "apiKey", "auth_token", "auth-token",
		"authtoken", "Authorization", "upstream_secret", "user_password",
		"private_key", "bearer_token", "request_signature",
	}
	for _, k := range dropped {
		if !isCredentialShapedKey(k) {
			t.Errorf("%q reaches the span but looks like a credential", k)
		}
	}

	kept := []string{"author", "authority", "author_id", "authored_at", "routing_weight", "store"}
	for _, k := range kept {
		if isCredentialShapedKey(k) {
			t.Errorf("%q is an ordinary field and must not be dropped", k)
		}
	}
}

// The dialect endpoints capture caller extras from their own raw body bytes,
// since they never build a canonical request the OTel plugin could read them
// from. That capture only reaches a span if it happens before the pipeline
// runs — a later change wired h.engine.Process onto these two handlers, so the calls
// that were inert when they were written are now live.
//
// Asserted against the source for the same reason TestBillableHandlersRunThePipeline
// is: the failure mode is an omission or a reordering, not a wrong value.
func TestDialectHandlersCaptureCallerExtrasBeforeThePipeline(t *testing.T) {
	// The Anthropic capture moved into a shared resolver. Check that helper
	// and each entry point separately: concatenating files could hide a
	// missing call (or a late call) in Messages or count_tokens.
	for _, tc := range []struct {
		file, function, capture string
		dispatch                []string
	}{
		{"anthropic_route.go", "resolveAnthropicRoute", "applyCallerExtrasFromBody(", []string{"h.resolveRoute("}},
		{"handlers_anthropic.go", "AnthropicMessages", "h.resolveAnthropicRoute(", []string{
			"h.handleAnthropicStream(", "h.handleAnthropicNonStream(",
			"h.handleAnthropicStreamViaCanonical(", "h.handleAnthropicNonStreamViaCanonical(", "h.engine.Process(",
		}},
		{"handlers_anthropic.go", "AnthropicCountTokens", "h.resolveAnthropicRoute(", []string{"h.engine.Process("}},
		{"handlers_genai.go", "GenAIHandler", "applyCallerExtrasFromBody(", []string{
			"h.handleGenAINativeOnly(", "h.handleGenAINonStream(", "h.handleGenAIStream(",
			"h.handleGenAINonStreamViaCanonical(", "h.handleGenAIStreamViaCanonical(", "h.engine.Process(",
		}},
	} {
		t.Run(tc.function, func(t *testing.T) {
			src, err := os.ReadFile(tc.file)
			if err != nil {
				t.Fatalf("read %s: %v", tc.file, err)
			}
			text := string(src)
			start := strings.Index(text, "func (h *Handlers) "+tc.function+"(")
			if start < 0 {
				t.Fatalf("%s has no %s handler", tc.file, tc.function)
			}
			text = text[start:]
			if end := strings.Index(text, "\nfunc "); end >= 0 {
				text = text[:end]
			}
			capture := strings.Index(text, tc.capture)
			if capture < 0 {
				t.Fatalf("%s never calls %s; caller body fields reach no span", tc.function, tc.capture)
			}
			foundDispatch := false
			for _, call := range tc.dispatch {
				if process := strings.Index(text, call); process >= 0 {
					foundDispatch = true
					if capture > process {
						t.Errorf("%s captures caller extras after %s; the pipeline would read empty extras", tc.function, call)
					}
				}
			}
			if !foundDispatch {
				t.Fatalf("%s has no routing or pipeline dispatch", tc.function)
			}
		})
	}
}

// ocr_pages is the page count the cost plugin
// prices OCR by; a caller cannot plant it on any endpoint.
func TestOCRPagesMetadataKeyReserved(t *testing.T) {
	for _, k := range []string{models.OCRPagesMetadataKey, "OCR_PAGES"} {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but the cost plugin owns it", k)
		}
	}
}

// The rerank handler records the upstream's
// billed search units under this key, so no caller may set it on any
// endpoint (it would be logged as gateway evidence, and a content_mode none
// flush strips caller keys).
func TestRerankSearchUnitsMetadataKeyReserved(t *testing.T) {
	for _, k := range []string{models.RerankSearchUnitsMetadataKey, "Search_Units"} {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but the rerank handler owns it", k)
		}
	}
}

// A request with a malformed header still goes through, so a caller sending
// one today does not start to fail, but the response says why its dimensions
// are missing.
func TestMalformedMetadataHeaderIsReportedToTheCaller(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createTestServer(t, mock.URL)

	for _, tc := range []struct {
		name, header, want string
	}{
		{"not json", `{application: "billing"`, "x-agentcc-metadata is not a JSON object"},
		{"valid", `{"application":"billing"}`, ""},
		{"absent", "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
			req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body))
			if tc.header != "" {
				req.Header.Set("x-agentcc-metadata", tc.header)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
			}
			if got := w.Header().Get("x-agentcc-metadata-error"); got != tc.want {
				t.Errorf("x-agentcc-metadata-error = %q, want %q", got, tc.want)
			}
		})
	}
}

// The request-id middleware folds x-agentcc-request-id, the session headers
// and the property headers into x-agentcc-metadata, replacing a caller's
// header that is not a JSON object. The response still says why the caller's
// dimensions are missing, and a caller cannot set the middleware's mark.
func TestMalformedMetadataHeaderIsReportedWhenHeadersAreFolded(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createTestServer(t, mock.URL)

	const flagged = "x-agentcc-metadata is not a JSON object"
	for _, tc := range []struct {
		name string
		hdr  map[string]string
		want string
	}{
		{"client request id", map[string]string{"x-agentcc-metadata": `{application: "billing"`, "x-agentcc-request-id": "client-1"}, flagged},
		{"property", map[string]string{"x-agentcc-metadata": `["a"]`, "x-agentcc-property-env": "prod"}, flagged},
		{"session name", map[string]string{"x-agentcc-metadata": `null`, "x-agentcc-session-name": "s"}, flagged},
		{"valid, folded", map[string]string{"x-agentcc-metadata": `{"application":"billing"}`, "x-agentcc-request-id": "client-1"}, ""},
		{"forged mark", map[string]string{"x-agentcc-metadata": `{"application":"billing"}`, "X-Agentcc-Metadata-Malformed": "5"}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
			req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body))
			for k, v := range tc.hdr {
				req.Header.Set(k, v)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
			}
			if got := w.Header().Get("x-agentcc-metadata-error"); got != tc.want {
				t.Errorf("x-agentcc-metadata-error = %q, want %q", got, tc.want)
			}
		})
	}
}

// Requests on config-file keys write no log row, so a malformed header is
// also logged with the request's ID, and without the header's value.
func TestMalformedMetadataHeaderIsLogged(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&buf, &slog.HandlerOptions{Level: slog.LevelWarn})))
	defer slog.SetDefault(prev)

	const header = `{"tenant": "acme-secret-value"`
	rc := &models.RequestContext{RequestID: "req-123", Metadata: map[string]string{}}
	parseMetadataHeader(header, rc)

	rec := metadataErrorRecord(t, buf.Bytes())
	if rec == nil {
		t.Fatalf("no warning that the header is not a JSON object; log: %q", buf.String())
	}
	if rec["level"] != "WARN" {
		t.Errorf("level = %v, want WARN", rec["level"])
	}
	if rec["request_id"] != "req-123" {
		t.Errorf("request_id = %v, want req-123", rec["request_id"])
	}
	if rec["header_bytes"] != float64(len(header)) {
		t.Errorf("header_bytes = %v, want %d", rec["header_bytes"], len(header))
	}
	if strings.Contains(buf.String(), "acme-secret-value") {
		t.Errorf("the log carries the header's value: %s", buf.String())
	}

	// A header the request-id middleware replaced with its folded headers is
	// logged with the caller's header length, which the mark carries.
	buf.Reset()
	r := httptest.NewRequest("POST", "/v1/chat/completions", nil)
	r.Header.Set("x-agentcc-metadata", `{"client_request_id":"client-1"}`)
	r.Header.Set(middleware.HeaderMetadataMalformed, "23")
	readMetadataHeader(&models.RequestContext{RequestID: "req-125", Metadata: map[string]string{}}, r)
	if rec := metadataErrorRecord(t, buf.Bytes()); rec == nil || rec["request_id"] != "req-125" || rec["header_bytes"] != float64(23) {
		t.Errorf("folded header's record = %v, want request_id req-125 and header_bytes 23", rec)
	}

	buf.Reset()
	parseMetadataHeader(`{"tenant":"ok"}`, &models.RequestContext{RequestID: "req-124", Metadata: map[string]string{}})
	if rec := metadataErrorRecord(t, buf.Bytes()); rec != nil {
		t.Errorf("a valid header was logged: %v", rec)
	}
}

// metadataErrorRecord is the malformed-header warning among the JSON log
// lines in out, or nil. Other lines are skipped: goroutines another test left
// running may log while this one runs.
func metadataErrorRecord(t *testing.T, out []byte) map[string]any {
	t.Helper()
	for _, line := range bytes.Split(out, []byte("\n")) {
		var rec map[string]any
		if json.Unmarshal(line, &rec) == nil && rec["msg"] == "x-agentcc-metadata is not a JSON object" {
			return rec
		}
	}
	return nil
}
