package manifest

import (
	"encoding/json"
	"errors"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors/schema"
)

func headerTriggerDocument(t *testing.T) map[string]any {
	doc := triggerDocument(t)
	e := firstTrigger(doc)
	p := e["payload"].(map[string]any)
	p["identitySource"], p["eventIdHeader"], p["eventTypeHeader"] = "headers", "X-Fixture-ID", "X-Fixture-Type"
	citeTrigger(e)
	return doc
}

func TestTriggerAdapterManifestShape(t *testing.T) {
	for _, kind := range []string{"headers", "slack-v0", "base64", "hex"} {
		t.Run(kind, func(t *testing.T) {
			doc := headerTriggerDocument(t)
			e := firstTrigger(doc)
			s := e["signature"].(map[string]any)
			switch kind {
			case "slack-v0":
				s["format"], s["prefix"], s["header"] = "slack-v0", "v0=", "X-Slack-Signature"
			case "base64", "hex":
				s["encoding"] = kind
			}
			citeTrigger(e)
			fsys := fixture(t)
			put(fsys, triggerFixturePath, string(triggerBytes(t, doc)))
			a := mustLoad(t, fsys).App("linear")
			p := a.Provider("linear-mcp")
			got := TriggerEvents(a, p, func(TriggerEvent) bool { return true })
			if len(got) != 1 || got[0].Payload.EventIDHeader != "X-Fixture-ID" || got[0].Payload.EventTypeHeader != "X-Fixture-Type" {
				t.Fatalf("named identity must survive load and discovery: %+v", got)
			}
			if (kind == "base64" || kind == "hex") && got[0].Signature.Encoding != kind {
				t.Fatal("signature encoding lost")
			}
		})
	}
	for _, tc := range []struct {
		name, field string
		edit        func(map[string]any, map[string]any)
	}{
		{"missing id header", "/payload/eventIdHeader", func(s, p map[string]any) { delete(p, "eventIdHeader") }},
		{"missing type header", "/payload/eventTypeHeader", func(s, p map[string]any) { delete(p, "eventTypeHeader") }},
		{"empty header", "/payload/eventIdHeader", func(s, p map[string]any) { p["eventIdHeader"] = "" }},
		{"header injection", "/payload/eventTypeHeader", func(s, p map[string]any) { p["eventTypeHeader"] = "X-Type\r\n" }},
		{"long header", "/payload/eventIdHeader", func(s, p map[string]any) { p["eventIdHeader"] = strings.Repeat("a", 65) }},
		{"wrong id view", "/payload", func(s, p map[string]any) { p["eventIdPointer"] = "/delivery" }},
		{"wrong type view", "/payload", func(s, p map[string]any) { p["eventTypePointer"] = "/event" }},
		{"payload with headers", "/payload", func(s, p map[string]any) { p["identitySource"] = "payload" }},
		{"implicit payload with headers", "/payload", func(s, p map[string]any) { delete(p, "identitySource") }},
		{"github with custom headers", "/payload", func(s, p map[string]any) { p["identitySource"] = "github-headers" }},
		{"slack prefix", "/signature/prefix", func(s, p map[string]any) { s["format"] = "slack-v0" }},
		{"slack base64", "/signature/encoding", func(s, p map[string]any) { s["format"], s["prefix"], s["encoding"] = "slack-v0", "v0=", "base64" }},
		{"stripe base64", "/signature/encoding", func(s, p map[string]any) { s["format"], s["prefix"], s["encoding"] = "stripe-v1", "v1=", "base64" }},
		{"unknown encoding", "/signature/encoding", func(s, p map[string]any) { s["encoding"] = "base64url" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			doc := headerTriggerDocument(t)
			e := firstTrigger(doc)
			tc.edit(e["signature"].(map[string]any), e["payload"].(map[string]any))
			citeTrigger(e)
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			wantError(t, errors.Join(errs...), "/triggers/events/0"+tc.field)
		})
	}
}

func TestTriggerAdapterFactsRequireSources(t *testing.T) {
	for _, fact := range []string{"payload.eventIdHeader", "payload.eventTypeHeader", "signature.encoding"} {
		doc := headerTriggerDocument(t)
		e := firstTrigger(doc)
		e["signature"].(map[string]any)["encoding"] = "base64"
		citeTrigger(e)
		sources := e["sources"].([]any)
		for i, source := range sources {
			if source.(map[string]any)["fact"] == fact {
				e["sources"] = append(sources[:i], sources[i+1:]...)
				break
			}
		}
		_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
		wantError(t, errors.Join(errs...), fact+" needs a source")
	}
}

func TestTriggerHeaderContractSemver(t *testing.T) {
	for _, field := range []string{"eventIdHeader", "eventTypeHeader"} {
		doc := headerTriggerDocument(t)
		before, errs := parseProvider("fixture.json", triggerBytes(t, doc))
		if len(errs) != 0 {
			t.Fatal(errs)
		}
		firstTrigger(doc)["payload"].(map[string]any)[field] = "X-Other"
		after, errs := parseProvider("fixture.json", triggerBytes(t, doc))
		if len(errs) != 0 {
			t.Fatal(errs)
		}
		change, err := SemverDiff(before, after)
		if err != nil || change.Bump != BumpMajor {
			t.Fatalf("changed %s: %+v %v", field, change, err)
		}
	}
}

func twilioTriggerDocument(t *testing.T) map[string]any {
	doc := triggerDocument(t)
	e := firstTrigger(doc)
	e["signature"] = map[string]any{"scheme": "hmac-sha256", "header": "X-Twilio-Signature", "prefix": "", "format": "twilio-sha1", "encoding": "base64"}
	e["payload"] = map[string]any{"eventIdPointer": "/MessageSid", "eventTypePointer": "/SmsStatus", "identitySource": "payload"}
	citeTrigger(e)
	return doc
}

func TestTriggerTwilioManifestShape(t *testing.T) {
	fsys := fixture(t)
	put(fsys, triggerFixturePath, string(triggerBytes(t, twilioTriggerDocument(t))))
	a := mustLoad(t, fsys).App("linear")
	got := TriggerEvents(a, a.Provider("linear-mcp"), func(TriggerEvent) bool { return true })
	if len(got) != 1 || got[0].Signature.Format != "twilio-sha1" || got[0].Signature.Encoding != "base64" || got[0].Signature.Prefix == nil || *got[0].Signature.Prefix != "" {
		t.Fatalf("twilio-sha1 must survive load and discovery: %+v", got)
	}
	for _, tc := range []struct {
		name, field string
		edit        func(s map[string]any)
	}{
		{"prefix", "/signature/prefix", func(s map[string]any) { s["prefix"] = "sha1=" }},
		{"hex encoding", "/signature/encoding", func(s map[string]any) { s["encoding"] = "hex" }},
		{"default encoding", "/signature/encoding", func(s map[string]any) { delete(s, "encoding") }},
		{"missing prefix", "/signature/prefix", func(s map[string]any) { delete(s, "prefix") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			doc := twilioTriggerDocument(t)
			e := firstTrigger(doc)
			tc.edit(e["signature"].(map[string]any))
			citeTrigger(e)
			_, errs := parseProvider("fixture.json", triggerBytes(t, doc))
			wantError(t, errors.Join(errs...), "/triggers/events/0"+tc.field)
		})
	}
}

func TestTriggerTwilioSchemaConstraints(t *testing.T) {
	defs := loadSchemaDoc(t, schema.Manifest)["$defs"].(map[string]any)
	if formats := defs["triggerFormat"].(map[string]any)["enum"].([]any); !slices.Contains(formats, any("twilio-sha1")) {
		t.Fatalf("schema triggerFormat lacks twilio-sha1: %v", formats)
	}
	var want any
	if err := json.Unmarshal([]byte(`{"if":{"required":["format"],"properties":{"format":{"const":"twilio-sha1"}}},"then":{"required":["encoding"],"properties":{"prefix":{"const":""},"encoding":{"const":"base64"}}}}`), &want); err != nil {
		t.Fatal(err)
	}
	if got := defs["triggerSignature"].(map[string]any)["allOf"].([]any); !slices.ContainsFunc(got, func(c any) bool { return reflect.DeepEqual(c, want) }) {
		t.Fatalf("schema triggerSignature lacks the twilio-sha1 constraint: %v", got)
	}
}
