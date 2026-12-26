package models

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// TestRedactPercentEncodedRegisteredValues verifies that registered credentials
// containing quotes, backticks, angle brackets, or backslashes are accepted by
// AddConfigSecrets and removed whole when partly percent-encoded in error text
// or upstream error bodies, without splitting the credential across text spans.
func TestRedactPercentEncodedRegisteredValues(t *testing.T) {
	doubleQuoteSecret := `pctspan-dquote"mid-918273`
	singleQuoteSecret := `pctspan-squote'mid-918274`
	backtickSecret := "pctspan-btick`mid-918275"
	angleSecret := `pctspan-angle<mid>918276`
	backslashSecret := `pctspan-bslash\mid-918277`

	AddConfigSecrets(
		doubleQuoteSecret,
		singleQuoteSecret,
		backtickSecret,
		angleSecret,
		backslashSecret,
	)

	cases := []struct {
		name     string
		message  string
		want     string
		mustDrop []string
	}{
		{
			name:     "double quote literal with percent-encoded dash",
			message:  `upstream rejected pctspan-dquote"mid%2D918273 in body`,
			want:     `upstream rejected ` + redacted + ` in body`,
			mustDrop: []string{"pctspan-dquote", "918273"},
		},
		{
			name:     "double quote percent-encoded with literal tail",
			message:  `upstream rejected "pctspan-dquote%22mid-918273" in body`,
			want:     `upstream rejected "` + redacted + `" in body`,
			mustDrop: []string{"pctspan-dquote", "918273"},
		},
		{
			name:     "double quote JSON-escaped with percent-encoded dash",
			message:  `{"error":"rejected pctspan-dquote\"mid%2d918273"}`,
			want:     `{"error":"rejected ` + redacted + `"}`,
			mustDrop: []string{"pctspan-dquote", "918273"},
		},
		{
			name:     "single quote literal with percent-encoded dash",
			message:  `upstream rejected pctspan-squote'mid%2D918274 in body`,
			want:     `upstream rejected ` + redacted + ` in body`,
			mustDrop: []string{"pctspan-squote", "918274"},
		},
		{
			name:     "single quote percent-encoded with literal tail",
			message:  `upstream rejected 'pctspan-squote%27mid-918274' in body`,
			want:     `upstream rejected '` + redacted + `' in body`,
			mustDrop: []string{"pctspan-squote", "918274"},
		},
		{
			name:     "backtick literal with percent-encoded dash",
			message:  "upstream rejected pctspan-btick`mid%2D918275 in body",
			want:     "upstream rejected " + redacted + " in body",
			mustDrop: []string{"pctspan-btick", "918275"},
		},
		{
			name:     "backtick percent-encoded with literal tail",
			message:  "upstream rejected `pctspan-btick%60mid-918275` in body",
			want:     "upstream rejected `" + redacted + "` in body",
			mustDrop: []string{"pctspan-btick", "918275"},
		},
		{
			name:     "angle brackets literal with percent-encoded prefix",
			message:  `upstream rejected pctspan%2Dangle<mid>918276 in body`,
			want:     `upstream rejected ` + redacted + ` in body`,
			mustDrop: []string{"pctspan", "918276"},
		},
		{
			name:     "angle brackets partly percent-encoded",
			message:  `upstream rejected <pctspan-angle%3Cmid>918276> in body`,
			want:     `upstream rejected <` + redacted + `> in body`,
			mustDrop: []string{"pctspan-angle", "918276"},
		},
		{
			name:     "angle brackets JSON-escaped with percent-encoded dash",
			message:  `{"error":"pctspan%2Dangle\u003cmid\u003e918276"}`,
			want:     `{"error":"` + redacted + `"}`,
			mustDrop: []string{"pctspan", "918276"},
		},
		{
			name:     "backslash literal with percent-encoded dash",
			message:  `upstream rejected pctspan-bslash\mid%2D918277 in body`,
			want:     `upstream rejected ` + redacted + ` in body`,
			mustDrop: []string{"pctspan-bslash", "918277"},
		},
		{
			name:     "backslash percent-encoded with literal tail",
			message:  `upstream rejected pctspan-bslash%5Cmid-918277 in body`,
			want:     `upstream rejected ` + redacted + ` in body`,
			mustDrop: []string{"pctspan-bslash", "918277"},
		},
		{
			name:     "backslash JSON-escaped with percent-encoded dash",
			message:  `{"error":"pctspan-bslash\\mid%2D918277"}`,
			want:     `{"error":"` + redacted + `"}`,
			mustDrop: []string{"pctspan-bslash", "918277"},
		},
		{
			name:     "malformed percent escape in same whitespace run does not block redaction",
			message:  `upstream rejected %zz:pctspan-bslash\mid%2D918277:%2 in body`,
			want:     `upstream rejected %zz:` + redacted + `:%2 in body`,
			mustDrop: []string{"pctspan-bslash", "918277"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := RedactForCaller(tc.message); got != tc.want {
				t.Errorf("RedactForCaller = %q, want %q", got, tc.want)
			}
			if got := RedactSecrets(tc.message); got != tc.want {
				t.Errorf("RedactSecrets = %q, want %q", got, tc.want)
			}
			if !ContainsRegisteredValue([]byte(tc.message)) {
				t.Errorf("ContainsRegisteredValue(%q) = false, want true", tc.message)
			}

			w := httptest.NewRecorder()
			WriteError(w, &APIError{
				Status:  http.StatusBadGateway,
				Type:    ErrTypeUpstream,
				Code:    "provider_502",
				Message: tc.message,
			})
			var resp ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
				t.Fatalf("decoding error response: %v", err)
			}
			if resp.Error.Message != tc.want {
				t.Errorf("WriteError message = %q, want %q", resp.Error.Message, tc.want)
			}
			for _, fragment := range tc.mustDrop {
				if strings.Contains(w.Body.String(), fragment) {
					t.Errorf("fragment %q survived in WriteError body: %s", fragment, w.Body.String())
				}
			}
		})
	}
}

func TestRequestContextContainsSecret_PercentEncodedSpecialChars(t *testing.T) {
	orgSecret := `org-pct-key"back` + "`" + `<angle>\tail-9911`
	rc := AcquireRequestContext()
	defer rc.Release()
	rc.AddLogSecrets(orgSecret)

	body := []byte(`{"error":{"message":"rejected org-pct-key%22back` + "`" + `<angle>\tail%2D9911"}}`)
	if !rc.ContainsSecret(body) {
		t.Fatalf("ContainsSecret = false for partly percent-encoded per-request secret, want true")
	}
	clean := []byte(`{"error":{"message":"rejected org-pct-key%22other"}}`)
	if rc.ContainsSecret(clean) {
		t.Fatalf("ContainsSecret = true for non-matching body, want false")
	}
}
