package manifest

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
)

const triggerFixturePath = "apps/linear/providers/linear-mcp.yaml"

// All event descriptions, URLs and dates below are synthetic fixture facts,
// not saved vendor evidence or claims about Linear's webhook protocol.
func triggerDocument(t *testing.T) map[string]any {
	t.Helper()
	v, err := decodeYAML(fixture(t)[triggerFixturePath].Data)
	if err != nil {
		t.Fatal(err)
	}
	doc := v.(map[string]any)
	event := map[string]any{
		"event": "issue.created", "description": "Synthetic issue event.", "delivery": "webhook",
		"signature":    map[string]any{"scheme": "hmac-sha256", "header": "X-Fixture-Signature", "prefix": "", "format": "raw"},
		"payload":      map[string]any{"eventIdPointer": "/id", "eventTypePointer": "/type", "identitySource": "payload", "occurredAtPointer": "/created"},
		"filterSchema": map[string]any{"type": "object", "properties": map[string]any{"/team": map[string]any{"type": "string", "enum": []any{"alpha", "beta"}}}, "additionalProperties": false},
	}
	citeTrigger(event)
	doc["triggers"] = map[string]any{"events": []any{event}}
	return doc
}

func citeTrigger(event map[string]any) {
	facts := []string{"event", "description", "delivery"}
	for _, parent := range []string{"signature", "payload"} {
		for _, field := range sortedNames(event[parent].(map[string]any)) {
			facts = append(facts, parent+"."+field)
		}
	}
	if _, ok := event["filterSchema"]; ok {
		facts = append(facts, "filterSchema")
	}
	sources := []any{}
	for _, fact := range facts {
		sources = append(sources, map[string]any{"fact": fact, "url": "https://linear.app/fixtures/webhooks", "fetchedAt": "2026-01-01"})
	}
	event["sources"] = sources
}

func firstTrigger(doc map[string]any) map[string]any {
	return doc["triggers"].(map[string]any)["events"].([]any)[0].(map[string]any)
}

func triggerBytes(t *testing.T, v any) []byte {
	t.Helper()
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestTriggerManifestShape(t *testing.T) {
	fsys := fixture(t)
	put(fsys, triggerFixturePath, string(triggerBytes(t, triggerDocument(t))))
	p := mustLoad(t, fsys).App("linear").Provider("linear-mcp")
	if p.Triggers == nil || len(p.Triggers.Events) != 1 || p.Triggers.Events[0].Signature.Prefix == nil || *p.Triggers.Events[0].Signature.Prefix != "" {
		t.Fatalf("valid cited event or explicit empty signature prefix lost: %+v", p.Triggers)
	}
	cases := []struct {
		name, field string
		edit        func(map[string]any)
	}{
		{"unknown delivery", "/delivery", func(e map[string]any) { e["delivery"] = "socket" }},
		{"missing id", "/payload/eventIdPointer", func(e map[string]any) { delete(e["payload"].(map[string]any), "eventIdPointer") }},
		{"missing type", "/payload/eventTypePointer", func(e map[string]any) { delete(e["payload"].(map[string]any), "eventTypePointer") }},
		{"empty id", "/payload/eventIdPointer", func(e map[string]any) { e["payload"].(map[string]any)["eventIdPointer"] = "" }},
		{"JSONPath", "/payload/eventIdPointer", func(e map[string]any) { e["payload"].(map[string]any)["eventIdPointer"] = "$.id" }},
		{"bad escape", "/payload/eventIdPointer", func(e map[string]any) { e["payload"].(map[string]any)["eventIdPointer"] = "/a~2b" }},
		{"trailing escape", "/payload/eventIdPointer", func(e map[string]any) { e["payload"].(map[string]any)["eventIdPointer"] = "/a~" }},
		{"long pointer", "/payload/eventIdPointer", func(e map[string]any) {
			e["payload"].(map[string]any)["eventIdPointer"] = "/" + strings.Repeat("a", 256)
		}},
		{"missing signature", "/signature", func(e map[string]any) { delete(e, "signature") }},
		{"missing scheme", "/signature/scheme", func(e map[string]any) { delete(e["signature"].(map[string]any), "scheme") }},
		{"unknown scheme", "/signature/scheme", func(e map[string]any) { e["signature"].(map[string]any)["scheme"] = "md5" }},
		{"missing header", "/signature/header", func(e map[string]any) { delete(e["signature"].(map[string]any), "header") }},
		{"header injection", "/signature/header", func(e map[string]any) { e["signature"].(map[string]any)["header"] = "X-Sig\r\nInjected" }},
		{"missing prefix", "/signature/prefix", func(e map[string]any) { delete(e["signature"].(map[string]any), "prefix") }},
		{"missing format", "/signature/format", func(e map[string]any) { delete(e["signature"].(map[string]any), "format") }},
		{"unknown format", "/signature/format", func(e map[string]any) { e["signature"].(map[string]any)["format"] = "prefix-strip" }},
		{"none with signature fields", "/signature", func(e map[string]any) { e["signature"].(map[string]any)["scheme"] = "none" }},
		{"stripe prefix", "/signature/prefix", func(e map[string]any) { e["signature"].(map[string]any)["format"] = "stripe-v1" }},
		{"github adapter pointers", "/payload", func(e map[string]any) {
			e["payload"].(map[string]any)["identitySource"] = "github-headers"
			e["payload"].(map[string]any)["eventIdPointer"] = "/delivery"
		}},
		{"unknown key", "/destination", func(e map[string]any) { e["destination"] = "https://example.com" }},
		{"unknown nested key", "/signature/secret", func(e map[string]any) { e["signature"].(map[string]any)["secret"] = "synthetic" }},
		{"null", "/filterSchema", func(e map[string]any) { e["filterSchema"] = nil }},
		{"empty name", "/event", func(e map[string]any) { e["event"] = "" }},
		{"long description", "/description", func(e map[string]any) { e["description"] = strings.Repeat("x", 501) }},
		{"long name", "/event", func(e map[string]any) { e["event"] = strings.Repeat("x", 129) }},
		{"unknown identity source", "/payload/identitySource", func(e map[string]any) { e["payload"].(map[string]any)["identitySource"] = "arbitrary-header" }},
		{"empty sources", "/sources", func(e map[string]any) { e["sources"] = []any{} }},
		{"too many sources", "/sources", func(e map[string]any) {
			sources := []any{}
			for range 33 {
				sources = append(sources, e["sources"].([]any)[0])
			}
			e["sources"] = sources
		}},
		{"long prefix", "/signature/prefix", func(e map[string]any) { e["signature"].(map[string]any)["prefix"] = strings.Repeat("x", 65) }},
		{"unknown payload field", "/payload/transform", func(e map[string]any) { e["payload"].(map[string]any)["transform"] = "script" }},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			doc := triggerDocument(t)
			tc.edit(firstTrigger(doc))
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			wantError(t, errors.Join(errs...), "/triggers/events/0"+tc.field)
		})
	}
	for _, n := range []int{0, 2, 17} {
		t.Run(fmt.Sprintf("event count %d", n), func(t *testing.T) {
			doc := triggerDocument(t)
			events := []any{}
			for range n {
				events = append(events, firstTrigger(doc))
			}
			doc["triggers"].(map[string]any)["events"] = events
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			wantError(t, errors.Join(errs...), "/triggers/events")
		})
	}
	for _, kind := range []string{"escaped pointers", "stripe", "github", "poll", "none", "sixteen events"} {
		t.Run(kind, func(t *testing.T) {
			doc := triggerDocument(t)
			e := firstTrigger(doc)
			sig, payload := e["signature"].(map[string]any), e["payload"].(map[string]any)
			switch kind {
			case "escaped pointers":
				payload["eventIdPointer"] = "/a~1b/~0id"
			case "stripe":
				sig["format"], sig["prefix"], sig["header"] = "stripe-v1", "v1=", "Stripe-Signature"
			case "github":
				payload["identitySource"] = "github-headers"
				delete(payload, "occurredAtPointer")
			case "poll":
				e["delivery"] = "poll"
			case "none":
				e["signature"] = map[string]any{"scheme": "none"}
			case "sixteen events":
				events := []any{}
				for i := range 16 {
					next := firstTrigger(triggerDocument(t))
					next["event"] = fmt.Sprintf("event.%d", i)
					events = append(events, next)
				}
				doc["triggers"].(map[string]any)["events"] = events
			}
			citeTrigger(e)
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			if len(errs) != 0 {
				t.Fatal(errors.Join(errs...))
			}
		})
	}
}

func TestTriggerSources(t *testing.T) {
	original := triggerDocument(t)
	for i, s := range firstTrigger(original)["sources"].([]any) {
		fact := s.(map[string]any)["fact"].(string)
		t.Run("missing "+fact, func(t *testing.T) {
			doc := triggerDocument(t)
			e := firstTrigger(doc)
			sources := e["sources"].([]any)
			e["sources"] = append(sources[:i], sources[i+1:]...)
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			wantError(t, errors.Join(errs...), "/triggers/events/0", fact+" needs a source")
		})
	}
	doc := triggerDocument(t)
	firstTrigger(doc)["sources"].([]any)[0].(map[string]any)["fact"] = "payload.eventIDPointer"
	_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
	wantError(t, errors.Join(errs...), "/triggers/events/0", "payload.eventIDPointer", "which this record does not have")
	// Existing provider facts stay provider-relative, not array-indexed.
	doc = triggerDocument(t)
	doc["sources"] = []any{}
	_, errs = parseProvider("fixture.json", triggerBytes(t, doc))
	wantError(t, errors.Join(errs...), "transport.url needs a source", "auth.oauth2.authorizeUrl needs a source")
}

func TestTriggerFilterSchema(t *testing.T) {
	for _, filter := range []string{
		`{}`, `{"type":"array"}`, `{"type":"object","properties":{},"additionalProperties":true}`,
		`{"type":"object","properties":{"id":{"type":"string"}},"additionalProperties":false}`,
		`{"type":"object","properties":{"/id":{}},"additionalProperties":false}`,
		`{"type":"object","properties":{"/id":{"type":"object"}},"additionalProperties":false}`,
		`{"type":"object","properties":{"/id":{"pattern":".*"}},"additionalProperties":false}`,
		`{"type":"object","properties":{"/id":{"$ref":"https://example.com"}},"additionalProperties":false}`,
		`{"type":"object","properties":{"/id":{"const":{}}},"additionalProperties":false}`,
		`{"type":"object","properties":{"/id":{"enum":[]}},"additionalProperties":false}`,
		`{"type":"object","properties":{"/id":{"enum":[[]]}},"additionalProperties":false}`,
		`{"type":"object","properties":{},"additionalProperties":false,"script":"run"}`,
	} {
		t.Run(filter, func(t *testing.T) {
			doc := triggerDocument(t)
			var v any
			if err := json.Unmarshal([]byte(filter), &v); err != nil {
				t.Fatal(err)
			}
			firstTrigger(doc)["filterSchema"] = v
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			wantError(t, errors.Join(errs...), "/triggers/events/0/filterSchema")
		})
	}
}

func TestTriggerFilterSchemaBounds(t *testing.T) {
	for _, tc := range []struct {
		name       string
		properties map[string]any
		valid      bool
	}{
		{"empty schema", map[string]any{}, true},
		{"scalar predicates", map[string]any{
			"/string": map[string]any{"const": "alpha"}, "/number": map[string]any{"type": "number", "const": 2},
			"/integer": map[string]any{"type": "integer"}, "/boolean": map[string]any{"const": true},
			"/nullable": map[string]any{"type": "null", "enum": []any{nil}},
		}, true},
		{"duplicate enum", map[string]any{"/id": map[string]any{"enum": []any{"a", "a"}}}, false},
		{"long scalar", map[string]any{"/id": map[string]any{"const": strings.Repeat("x", 257)}}, false},
		{"scalar at limit", map[string]any{"/id": map[string]any{"const": strings.Repeat("x", 256)}}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			doc := triggerDocument(t)
			firstTrigger(doc)["filterSchema"] = map[string]any{"type": "object", "properties": tc.properties, "additionalProperties": false}
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			if (len(errs) == 0) != tc.valid {
				t.Fatalf("valid = %v, want %v: %v", len(errs) == 0, tc.valid, errs)
			}
		})
	}
	for _, n := range []int{16, 17} {
		doc := triggerDocument(t)
		props := map[string]any{}
		for i := range n {
			props[fmt.Sprintf("/field%d", i)] = map[string]any{"const": "a"}
		}
		firstTrigger(doc)["filterSchema"].(map[string]any)["properties"] = props
		_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
		if (len(errs) == 0) != (n == 16) {
			t.Fatalf("%d properties: %v", n, errs)
		}
	}
	for _, n := range []int{32, 33} {
		doc := triggerDocument(t)
		choices := []any{}
		for i := range n {
			choices = append(choices, i)
		}
		firstTrigger(doc)["filterSchema"].(map[string]any)["properties"] = map[string]any{"/id": map[string]any{"enum": choices}}
		_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
		if (len(errs) == 0) != (n == 32) {
			t.Fatalf("%d enum choices: %v", n, errs)
		}
	}
	doc := triggerDocument(t)
	props := map[string]any{}
	for i := range 16 {
		choices := []any{}
		for j := range 32 {
			choices = append(choices, fmt.Sprintf("%03d%s", j, strings.Repeat("x", 250)))
		}
		props[fmt.Sprintf("/field%d", i)] = map[string]any{"enum": choices}
	}
	firstTrigger(doc)["filterSchema"].(map[string]any)["properties"] = props
	_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
	wantError(t, errors.Join(errs...), "/triggers/events/0/filterSchema")
}

func TestTriggerFilterEnumPreservesIntegerPrecision(t *testing.T) {
	app := mustLoad(t, fixture(t)).App("linear")
	for _, tc := range []struct {
		name, values string
		valid        bool
	}{
		{"adjacent above float precision", `[9007199254740992,9007199254740993]`, true},
		{"adjacent negative integers", `[-9007199254740992,-9007199254740993]`, true},
		{"adjacent beyond int64", `[9223372036854775808,9223372036854775809]`, true},
		{"adjacent beyond uint64", `[18446744073709551616,18446744073709551617]`, true},
		{"adjacent below int64", `[-9223372036854775809,-9223372036854775810]`, true},
		{"adjacent decimal integers", `[9007199254740992.0,9007199254740993.0]`, true},
		{"equivalent large exponent integer", `[9007199254740993,9.007199254740993e15]`, false},
		{"distinct large exponents", `[1e10000000,2e10000000]`, true},
		{"actual repeated integer", `[9007199254740993,9007199254740993]`, false},
		{"mixed scalar types", `[9007199254740993,"9007199254740993"]`, true},
		{"equivalent decimal integers", `[9007199254740993,9007199254740993.0]`, false},
		{"equivalent exponent", `[1,1e0]`, false},
		{"signed zero", `[-0,0.0]`, false},
		{"large exponent without allocation", `[1e10000000,10e9999999]`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			schema := json.RawMessage(`{"type":"object","properties":{"/id":{"enum":` + tc.values + `}},"additionalProperties":false}`)
			if got := validTriggerFilter(schema); got != tc.valid {
				t.Fatalf("validTriggerFilter(%s) = %v, want %v", tc.values, got, tc.valid)
			}
			doc := triggerDocument(t)
			firstTrigger(doc)["filterSchema"] = schema
			raw := triggerBytes(t, doc) // RawMessage avoids rounding in the fixture itself.
			assertEvents := func(t *testing.T, p *Provider) {
				t.Helper()
				events := TriggerEvents(app, p, func(TriggerEvent) bool { return true })
				if len(events) != 1 {
					t.Fatalf("loaded event disappeared: %+v", events)
				}
				var exact struct {
					Properties map[string]struct{ Enum json.RawMessage }
				}
				if err := json.Unmarshal(events[0].FilterSchema, &exact); err != nil {
					t.Fatal(err)
				}
				if got := string(exact.Properties["/id"].Enum); got != tc.values {
					t.Fatalf("enum changed through load/discovery: %s, want %s", got, tc.values)
				}
			}
			for _, extension := range []string{"json", "yaml"} {
				t.Run(extension, func(t *testing.T) {
					p, errs := parseProvider("fixture."+extension, raw)
					if !tc.valid {
						wantError(t, errors.Join(errs...), "/triggers/events/0/filterSchema")
						return
					}
					if len(errs) != 0 {
						t.Fatal(errors.Join(errs...))
					}
					assertEvents(t, p)
				})
			}
			fsys := fixture(t)
			put(fsys, triggerFixturePath, string(raw))
			if tc.valid {
				assertEvents(t, mustLoad(t, fsys).App("linear").Provider("linear-mcp"))
			} else {
				wantLoadError(t, fsys, "/triggers/events/0/filterSchema")
			}
		})
	}
}

func TestTriggerFilterLoaderStrictness(t *testing.T) {
	for _, extension := range []string{"json", "yaml"} {
		raw := string(triggerBytes(t, triggerDocument(t)))
		duplicate := strings.Replace(raw, `"filterSchema":`, `"filterSchema":{},"filterSchema":`, 1)
		_, errs := parseProvider("fixture."+extension, []byte(duplicate))
		wantError(t, errors.Join(errs...), "duplicate key")
	}
	// Numeric YAML predicates use JSON decimal notation, never a lossy float
	// conversion. Quoted scalars remain strings even when they look numeric.
	for _, value := range []string{`.5`, `+1.0`, `0x10`, `.inf`, `.nan`, `1_000`} {
		doc := triggerDocument(t)
		firstTrigger(doc)["filterSchema"] = json.RawMessage(`{"type":"object","properties":{"/id":{"const":0}},"additionalProperties":false}`)
		raw := strings.Replace(string(triggerBytes(t, doc)), `"const":0`, `"const":`+value, 1)
		_, errs := parseProvider("fixture.yaml", []byte(raw))
		wantError(t, errors.Join(errs...), "/triggers/events/0/filterSchema")
	}
	for _, value := range []string{`9007199254740993.0`, `9223372036854775809`, `"9007199254740993.0"`} {
		for _, extension := range []string{"json", "yaml"} {
			doc := triggerDocument(t)
			firstTrigger(doc)["filterSchema"] = json.RawMessage(`{"type":"object","properties":{"/id":{"const":` + value + `}},"additionalProperties":false}`)
			p, errs := parseProvider("fixture."+extension, triggerBytes(t, doc))
			if len(errs) != 0 {
				t.Fatal(errors.Join(errs...))
			}
			var exact struct {
				Properties map[string]struct{ Const json.RawMessage }
			}
			if err := json.Unmarshal(p.Triggers.Events[0].FilterSchema, &exact); err != nil {
				t.Fatal(err)
			}
			if got := string(exact.Properties["/id"].Const); got != value {
				t.Fatalf("const became %s, want %s", got, value)
			}
		}
	}
}

func TestTriggerEligibility(t *testing.T) {
	fsys := fixture(t)
	put(fsys, triggerFixturePath, string(triggerBytes(t, triggerDocument(t))))
	a := mustLoad(t, fsys).App("linear")
	p := a.Provider("linear-mcp")
	yes := func(TriggerEvent) bool { return true }
	if events := TriggerEvents(a, p, yes); len(events) != 1 || events[0].Event != "issue.created" {
		t.Fatalf("eligible = %+v", events)
	}
	for _, tc := range []struct {
		name    string
		edit    func(*Provider)
		adapter func(TriggerEvent) bool
	}{
		{"absent block", func(p *Provider) { p.Triggers = nil }, yes},
		{"unsigned", func(p *Provider) {
			e := &p.Triggers.Events[0]
			e.Signature = TriggerSignature{Scheme: "none"}
			kept := []Source{}
			for _, s := range e.Sources {
				if !strings.HasPrefix(s.Fact, "signature.") || s.Fact == "signature.scheme" {
					kept = append(kept, s)
				}
			}
			e.Sources = kept
		}, yes},
		{"poll has no webhook adapter", func(p *Provider) { p.Triggers.Events[0].Delivery = "poll" }, func(e TriggerEvent) bool { return e.Delivery == "webhook" }},
		{"absent adapter", func(*Provider) {}, nil},
		{"unauthorized adapter", func(*Provider) {}, func(TriggerEvent) bool { return false }},
		{"uncited", func(p *Provider) { p.Triggers.Events[0].Sources = nil }, yes},
		{"nonvendor source", func(p *Provider) { p.Triggers.Events[0].Sources[0].URL = "https://linear.app.example.com/docs" }, yes},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var copy Provider
			if err := json.Unmarshal(triggerBytes(t, p), &copy); err != nil {
				t.Fatal(err)
			}
			tc.edit(&copy)
			if got := TriggerEvents(a, &copy, tc.adapter); got == nil || len(got) != 0 {
				t.Fatalf("must return empty nonnil events, got %+v", got)
			}
		})
	}
	if got := TriggerEvents(nil, p, yes); len(got) != 0 {
		t.Fatal("unknown vendor must not list")
	}
}
