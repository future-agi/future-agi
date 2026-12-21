package middleware

import (
	"net/http"
	"testing"
)

// A folded header replaces an x-agentcc-metadata that is not a JSON object.
// The replacement is marked, so the readers still flag the caller's header,
// and the folded keys are kept.
func TestFoldMarksAMalformedMetadataHeader(t *testing.T) {
	for _, tc := range []struct {
		name, metadata, want string
	}{
		{"not json", `{application: "billing"`, "23"},
		{"an array", `["a","b"]`, "9"},
		{"null", `null`, "4"},
		{"an object", `{"application":"billing"}`, ""},
		{"absent", "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			hdr := map[string]string{"x-agentcc-property-env": "prod"}
			if tc.metadata != "" {
				hdr["x-agentcc-metadata"] = tc.metadata
			}
			_, seen := r7Serve(t, hdr)
			if got := seen.header.Get(HeaderMetadataMalformed); got != tc.want {
				t.Errorf("%s = %q, want %q", HeaderMetadataMalformed, got, tc.want)
			}
			if got := r7Metadata(t, seen)["env"]; got != "prod" {
				t.Errorf("metadata env = %q, want prod", got)
			}
		})
	}
}

// The mark is the fold's alone: one the caller sends is dropped, whether or
// not anything is folded.
func TestCallerCannotSendTheMalformedMetadataMark(t *testing.T) {
	for _, hdr := range []map[string]string{
		{"x-agentcc-metadata": `{"application":"billing"}`},
		{"x-agentcc-metadata": `{"application":"billing"}`, "x-agentcc-request-id": "client-1"},
		{},
	} {
		hdr[HeaderMetadataMalformed] = "12"
		w, seen := r7Serve(t, hdr)
		if w.Code != http.StatusOK {
			t.Fatalf("status %d, want 200", w.Code)
		}
		if got := seen.header.Get(HeaderMetadataMalformed); got != "" {
			t.Errorf("headers %v: the handler saw the caller's %s = %q", hdr, HeaderMetadataMalformed, got)
		}
	}
}
