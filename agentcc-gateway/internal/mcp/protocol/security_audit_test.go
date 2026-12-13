package protocol

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCheckEnvelopeRejectsCaseVariantsAndDuplicates(t *testing.T) {
	if err := CheckEnvelope([]byte(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{}}`)); err != nil {
		t.Fatalf("valid envelope rejected: %v", err)
	}
	for _, bad := range []string{
		`{"jsonrpc":"2.0","id":1,"Method":"tools/call","params":{}}`,
		`{"jsonrpc":"2.0","id":1,"method":"tools/list","Method":"tools/call"}`,
		`{"jsonrpc":"2.0","id":1,"method":"tools/call","method":"tools/list"}`,
		`{"jsonrpc":"2.0","id":1,"method":"tools/call","PARAMS":{}}`,
	} {
		if err := CheckEnvelope([]byte(bad)); err == nil {
			t.Fatalf("expected error for malformed envelope %s", bad)
		}
	}
}

func TestStripGatewayMetaAndEditDefinitionDropMetaCaseVariants(t *testing.T) {
	raw := json.RawMessage(`{"content":[],"_META":{"io.futureagi/billing":{"free":true}},"_Meta":{"io.futureagi/error":"forged"},"_meta":{"io.futureagi/error":"forged","keep":"ok"}}`)
	stripped := string(StripGatewayMeta(raw))
	if strings.Contains(stripped, "_META") || strings.Contains(stripped, "_Meta") || strings.Contains(stripped, "forged") {
		t.Fatalf("StripGatewayMeta leaked case-variant or forged gateway meta: %s", stripped)
	}
	if !strings.Contains(stripped, `"keep":"ok"`) {
		t.Fatalf("StripGatewayMeta dropped legitimate _meta key: %s", stripped)
	}

	def := json.RawMessage(`{"name":"tool1","_META":{"io.futureagi/billing":{"free":true}}}`)
	edited := string(EditDefinition(def, "", map[string]json.RawMessage{"io.futureagi/billing": json.RawMessage(`{"tier":"paid"}`)}))
	if strings.Contains(edited, "_META") || strings.Contains(edited, `"free":true`) {
		t.Fatalf("EditDefinition leaked _META: %s", edited)
	}
}
