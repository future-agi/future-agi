package server

import "testing"

func TestRedactAnswerErrors(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			"error message, other fields as sent",
			`{"id":"r1", "status":"failed","error":{"code":"server_error","message":"call to https://provider.invalid/v1?key=SYNTHK1&alt=sse failed"}}`,
			`{"id":"r1", "status":"failed","error":{"code":"server_error","message":"call to https://provider.invalid/v1?key=REDACTED&alt=sse failed"}}`,
		},
		{
			"last_error in a list, escaped slashes",
			`{"object":"list","data":[{"id":"run1","last_error":{"code":"x","message":"https:\/\/u:SYNTHP2@provider.invalid\/v1"}}],"has_more":false}`,
			`{"object":"list","data":[{"id":"run1","last_error":{"code":"x","message":"https://u:REDACTED@provider.invalid/v1"}}],"has_more":false}`,
		},
		{
			"error as a string",
			`{"id":"x","error":"https://provider.invalid/v1?access_token=SYNTHT3"}`,
			`{"id":"x","error":"https://provider.invalid/v1?access_token=REDACTED"}`,
		},
		{
			"the model's output is not touched",
			`{"output":[{"type":"message","content":[{"type":"output_text","text":"see https://example.invalid/x?key=abc"}]}],"error":null}`,
			`{"output":[{"type":"message","content":[{"type":"output_text","text":"see https://example.invalid/x?key=abc"}]}],"error":null}`,
		},
		{
			"no credential",
			`{"error":{"message":"overloaded (https://provider.invalid/v1)"}}`,
			`{"error":{"message":"overloaded (https://provider.invalid/v1)"}}`,
		},
		{
			"not JSON is redacted whole",
			`upstream said https://provider.invalid/v1?sig=SYNTHS4 {`,
			`upstream said https://provider.invalid/v1?sig=REDACTED {`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := string(redactAnswerErrors([]byte(tc.in))); got != tc.want {
				t.Errorf("got  %s\nwant %s", got, tc.want)
			}
		})
	}
}
