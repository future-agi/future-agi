package mcp

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// TestRedactErrorTextEveryString: on an error result redactErrorText rewrites
// every JSON string (member names, duplicates and case variants included) in
// place, except the values of the io.futureagi/* members of the result's
// _meta; whitespace, order and every other byte stay as written, and a
// successful result or a non-object is returned as is.
func TestRedactErrorTextEveryString(t *testing.T) {
	const leak = "GET https://provider.invalid/v1/x?key=SYNTHUK2001 failed"
	enc := func(s string) string { b, _ := json.Marshal(s); return string(b) }
	l, r := enc(leak), enc(privacy.RedactCredentials(leak, scrubMarker))
	const u = `"https://u:SYNTHPW2002@provider.invalid/"`
	ru := enc(privacy.RedactCredentials("https://u:SYNTHPW2002@provider.invalid/", scrubMarker))
	cases := []struct {
		name    string
		in      string
		isError bool
		want    string
	}{
		{"every_location",
			`{ "content" : [{"type":"resource_link","uri":` + l + `},{"type":"resource","resource":{"uri":` + l + `,"text":` + l + `}}],` +
				`"Content":[{"Text":` + l + `}],"structuredContent":{` + u + `:[1, 2],"e":` + l + `},` +
				`"_meta":{"io.futureagi/x":{"u":` + l + `},"upstream/e":` + l + `},"isError":true }`,
			false,
			`{ "content" : [{"type":"resource_link","uri":` + r + `},{"type":"resource","resource":{"uri":` + r + `,"text":` + r + `}}],` +
				`"Content":[{"Text":` + r + `}],"structuredContent":{` + ru + `:[1, 2],"e":` + r + `},` +
				`"_meta":{"io.futureagi/x":{"u":` + l + `},"upstream/e":` + r + `},"isError":true }`},
		{"escaped_strings_kept", `{"a":"q\"\\` + "x" + `","b":` + l + `}`, true,
			`{"a":"q\"\\` + "x" + `","b":` + r + `}`},
		{"nested_meta_not_gateway", `{"content":[{"_meta":{"io.futureagi/x":` + l + `}}]}`, true,
			`{"content":[{"_meta":{"io.futureagi/x":` + r + `}}]}`},
		{"success_unchanged", `{"structuredContent":{"e":` + l + `},"isError":false}`, false,
			`{"structuredContent":{"e":` + l + `},"isError":false}`},
		{"controls_unchanged", `{"structuredContent":{"e":"https://provider.invalid/v1/x?q=1"},"isError":true}`, false,
			`{"structuredContent":{"e":"https://provider.invalid/v1/x?q=1"},"isError":true}`},
		{"not_object", `[` + l + `]`, true, `[` + l + `]`},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := string(redactErrorText(json.RawMessage(c.in), c.isError)); got != c.want {
				t.Errorf("got  %s\nwant %s", got, c.want)
			}
		})
	}
}
