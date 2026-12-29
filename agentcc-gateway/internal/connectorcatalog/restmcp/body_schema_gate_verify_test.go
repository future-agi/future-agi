package restmcp

import (
	"strings"
	"testing"
)

// The verifier's round on the body gate: what it got past, or close to, is
// refused here through the same send path.

// TestBodySchemaGateRefusesUntypedItemShapes: Mailjet's Messages and To items
// declare closed objects without "type"; a nested list, a string or a null
// in their place is refused, not sent with Headers or a second message inside.
func TestBodySchemaGateRefusesUntypedItemShapes(t *testing.T) {
	headers := strings.TrimSuffix(gateMessage, "}") + `,"Headers":{"X-Marker-Hdr-61ab":"marker-header-61ab"}}`
	second := `{"From":{"Email":"marker-from2-61ab@example.test"},"To":[{"Email":"marker-to2-61ab@example.test"}],"TextPart":"marker-text2-61ab"}`
	for _, tc := range []struct {
		name, messages, pointer string
		secrets                 []string
	}{
		{"messages in a nested list", `[[` + headers + `,` + second + `]]`, "/body/Messages/0",
			withMarkers("X-Marker-Hdr-61ab", "marker-header-61ab", "marker-from2-61ab@example.test", "marker-text2-61ab")},
		{"a message as text", `["marker-text-message-61ab"]`, "/body/Messages/0", []string{"marker-text-message-61ab"}},
		{"a null message", `[null]`, "/body/Messages/0", nil},
		{"a recipient as text", `[` + strings.Replace(gateMessage, `"To":[`, `"To":["marker-bare-61ab@example.test",`, 1) + `]`,
			"/body/Messages/0/To/0", withMarkers("marker-bare-61ab@example.test")},
		{"a recipient in a nested list", `[` + strings.Replace(gateMessage, `"To":[`,
			`"To":[[{"Email":"marker-nested-61ab@example.test","Vars":{"k":"marker-var-61ab"}}],`, 1) + `]`,
			"/body/Messages/0/To/0", withMarkers("marker-nested-61ab@example.test", "marker-var-61ab", "Vars")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":`+tc.messages+`}}`)
			assertGateRefused(t, r, reqs, "send_email", "type", tc.pointer, tc.secrets...)
		})
	}
}

// TestBodySchemaGateSendsShopifyNullVariables: a null variables is left out,
// as graphQLBody always did, and the query is sent.
func TestBodySchemaGateSendsShopifyNullVariables(t *testing.T) {
	r, reqs := gateCall(t, "shopify", shopQueryTl, `{"body":{"query":"{ shop { name } }","variables":null}}`)
	if res := decodeCall(t, r); res.IsError {
		t.Fatalf("refused: %s", res.text())
	}
	if len(reqs) != 1 || string(reqs[0].Body) != `{"query":"{ shop { name } }"}` {
		t.Fatalf("vendor got %d request(s): %q", len(reqs), reqsBodies(reqs))
	}
}

// TestBodySchemaGateRefusesABodyOfTooManyValues: the body's values are
// bounded before they are read into the validator's tree.
func TestBodySchemaGateRefusesABodyOfTooManyValues(t *testing.T) {
	values := strings.TrimSuffix(strings.Repeat("0,", maxArgumentValues), ",")
	r, reqs := gateCall(t, "shopify", shopQueryTl, `{"body":{"query":"{ shop { name } }","variables":{"v":[`+values+`]}}}`)
	assertGateRefused(t, r, reqs, shopQueryTl, "size", "/body")

	values = strings.TrimSuffix(strings.Repeat("0,", maxArgumentValues-10), ",")
	r, reqs = gateCall(t, "shopify", shopQueryTl, `{"body":{"query":"{ shop { name } }","variables":{"v":[`+values+`]}}}`)
	if res := decodeCall(t, r); res.IsError || len(reqs) != 1 {
		t.Fatalf("a body under the bound: isError=%v, %d request(s)", res.IsError, len(reqs))
	}
}

// TestBodySchemaGateUnknownArgumentNamesNoKey: a top-level name the tool does
// not define is refused without repeating it (it may be an address).
func TestBodySchemaGateUnknownArgumentNamesNoKey(t *testing.T) {
	r, reqs := gateCall(t, "shopify", shopQueryTl, `{"body":{"query":"{ shop { name } }"},"marker-key-9c1d@example.test":1}`)
	res := decodeCall(t, r)
	if !res.IsError || len(reqs) != 0 || !strings.Contains(res.text(), "unknown argument") {
		t.Fatalf("isError=%v, %d request(s), text %q; want the unknown argument refusal", res.IsError, len(reqs), res.text())
	}
	if strings.Contains(r.Raw, "marker-key-9c1d") {
		t.Errorf("the refusal repeats the caller's argument name: %s", r.Raw)
	}
}

func reqsBodies(reqs []recorded) []string {
	out := make([]string, len(reqs))
	for i, r := range reqs {
		out[i] = string(r.Body)
	}
	return out
}
