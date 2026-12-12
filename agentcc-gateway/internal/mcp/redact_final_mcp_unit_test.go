package mcp

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// TestRedactErrorTextSplice: redactErrorText rewrites only the string value of
// each content block's text member (each duplicate and case variant) on an
// error result, every other byte as it was; anything else is returned as is.
func TestRedactErrorTextSplice(t *testing.T) {
	const leak = "GET https://provider.invalid/v1/x?key=SYNTHUK0001 failed"
	enc := func(s string) string { b, _ := json.Marshal(s); return string(b) }
	red := enc(privacy.RedactCredentials(leak, scrubMarker))
	cases := []struct {
		name    string
		in      string
		isError bool
		want    string
	}{
		{"duplicate_and_case_variant",
			`{"content":[{"type":"text","text":` + enc(leak) + `,"text":` + enc(leak) + `,"Text":` + enc(leak) + `,"uri":"https://provider.invalid/v1/x?key=SYNTHUK0002"}],"isError":true}`,
			false,
			`{"content":[{"type":"text","text":` + red + `,"text":` + red + `,"Text":` + red + `,"uri":` + enc(privacy.RedactCredentials("https://provider.invalid/v1/x?key=SYNTHUK0002", scrubMarker)) + `}],"isError":true}`},
		{"typed_is_error", `{"content":[{"type":"text","text":` + enc(leak) + `}]}`, true,
			`{"content":[{"type":"text","text":` + red + `}]}`},
		{"success_unchanged", `{"content":[{"type":"text","text":` + enc(leak) + `}],"isError":false}`, false,
			`{"content":[{"type":"text","text":` + enc(leak) + `}],"isError":false}`},
		{"non_string_text", `{"content":[{"type":"text","text":{"u":"x"}}],"isError":true}`, false,
			`{"content":[{"type":"text","text":{"u":"x"}}],"isError":true}`},
		{"content_not_array", `{"content":{"text":` + enc(leak) + `},"isError":true}`, false,
			`{"content":{"text":` + red + `},"isError":true}`},
		{"not_object", `[1,2]`, true, `[1,2]`},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := string(redactErrorText(json.RawMessage(c.in), c.isError)); got != c.want {
				t.Errorf("got  %s\nwant %s", got, c.want)
			}
		})
	}
}
