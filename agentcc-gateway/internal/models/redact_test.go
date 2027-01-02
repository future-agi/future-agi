package models

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"testing"
	"time"
)

const liveKey = "AIzaSyD-ThisIsTheShapeOfARealGoogleKey_123456"

// The reported leak: a network failure on a Gemini call surfaced as a 502
// whose message carried the whole URL, API key included, into the caller's
// response body and into the request log.
func TestRedactCredentials_TheReportedGeminiError(t *testing.T) {
	message := `gemini: request failed: Post https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key=` +
		liveKey + `: http2: server sent GOAWAY and closed the connection; LastStreamID=77, ErrCode=NO_ERROR, debug="server_shutting_down"`

	got := RedactCredentials(message)

	if strings.Contains(got, liveKey) {
		t.Fatalf("the key survived redaction:\n%s", got)
	}
	// The rest of the message is what the message is for.
	for _, keep := range []string{"generativelanguage.googleapis.com", "GOAWAY", "server_shutting_down", "gemini-3-flash-preview"} {
		if !strings.Contains(got, keep) {
			t.Errorf("redaction removed %q, which is diagnostic, not secret:\n%s", keep, got)
		}
	}
}

func TestRedactCredentials(t *testing.T) {
	tests := []struct {
		name     string
		in       string
		mustDrop string
		mustKeep string
	}{
		{"key in a query", `Post https://host/v1?key=` + liveKey + `: boom`, liveKey, "host/v1"},
		{"api_key in a query", `GET https://host/v1?api_key=` + liveKey, liveKey, "host/v1"},
		{"access_token", `GET https://host/v1?access_token=` + liveKey, liveKey, "host/v1"},
		{"a password in the host", `Post https://user:` + liveKey + `@host/v1: boom`, liveKey, "user"},
		{"a quoted URL", `Post "https://host/v1?key=` + liveKey + `": boom`, liveKey, "host/v1"},
		{"a key beside a harmless param", `Post https://host/v1?alt=sse&key=` + liveKey, liveKey, "alt=sse"},
		{"two URLs in one message", `tried https://a/v1?key=` + liveKey + ` then https://b/v1?key=` + liveKey, liveKey, "https://b/v1"},
		{"api-key in a query", `Post https://host/openai/deployments/d/chat/completions?api-version=2024-10-21&api-key=` + liveKey + `: boom`, liveKey, "api-version=2024-10-21"},
		{"x-api-key in a query", `GET https://host/v1/messages?x-api-key=` + liveKey, liveKey, "host/v1/messages"},
		{"auth in a query", `Post https://host/v1/generate?auth=` + liveKey + `: boom`, liveKey, "host/v1/generate"},
		{"a parameter name in another case", `GET https://host/v1?X-Api-Key=` + liveKey + `&Auth=` + liveKey, liveKey, "host/v1"},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := RedactCredentials(tc.in)
			if strings.Contains(got, tc.mustDrop) {
				t.Errorf("the credential survived:\n%s", got)
			}
			if !strings.Contains(got, tc.mustKeep) {
				t.Errorf("%q was lost:\n%s", tc.mustKeep, got)
			}
		})
	}
}

// A message with nothing secret in it must come back untouched, or every
// upstream error becomes harder to read.
func TestRedactCredentials_LeavesOrdinaryMessagesAlone(t *testing.T) {
	for _, in := range []string{
		"provider error (HTTP 429): rate limit reached, retry in 30s",
		"gemini: request timed out",
		`Post https://generativelanguage.googleapis.com/v1beta/models/x:generateContent: connection refused`,
		"model gpt-4o is not configured for this provider",
	} {
		if got := RedactCredentials(in); got != in {
			t.Errorf("message was rewritten:\n  in:  %s\n  out: %s", in, got)
		}
	}
}

// Every error constructor redacts, so no call site has to remember to.
func TestErrorConstructors_Redact(t *testing.T) {
	withKey := "failed: Post https://host/v1?key=" + liveKey + ": boom"

	errs := map[string]*APIError{
		"upstream": ErrUpstreamProvider(0, withKey),
		"internal": ErrInternal(withKey),
		"timeout":  ErrGatewayTimeout(withKey),
		"bad":      ErrBadRequest("code", withKey),
	}
	for name, apiErr := range errs {
		if strings.Contains(apiErr.Message, liveKey) {
			t.Errorf("%s: the key reached the error message: %s", name, apiErr.Message)
		}
	}
}

// And the body actually written to the caller carries no credential.
func TestWriteError_Redacts(t *testing.T) {
	w := httptest.NewRecorder()
	WriteError(w, ErrUpstreamProvider(0, "failed: Post https://host/v1?key="+liveKey+": boom"))

	if w.Code != http.StatusBadGateway {
		t.Errorf("status = %d, want %d", w.Code, http.StatusBadGateway)
	}
	if strings.Contains(w.Body.String(), liveKey) {
		t.Errorf("the key reached the response body: %s", w.Body.String())
	}
}

// The text handed to the redactor is a caller's. An unknown model name of
// "https://host/" followed by a hundred thousand brackets reaches here through
// an unknown-model error, and trimming that suffix a byte at a time allocated
// gigabytes for one request.
func TestRedactCredentials_HostileTrailingPunctuation(t *testing.T) {
	hostile := "model https://host/v1?key=" + liveKey + strings.Repeat(")", 131072) + " not found"

	var before, after runtime.MemStats
	runtime.GC()
	runtime.ReadMemStats(&before)

	start := time.Now()
	got := RedactCredentials(hostile)
	elapsed := time.Since(start)

	runtime.ReadMemStats(&after)
	allocated := after.TotalAlloc - before.TotalAlloc

	if strings.Contains(got, liveKey) {
		t.Error("the credential survived redaction")
	}
	// The quadratic version allocated ~9 GB and took ~0.8s for this input.
	// A linear one needs a small multiple of the input, which is 128 KiB.
	if limit := uint64(32 << 20); allocated > limit {
		t.Errorf("allocated %d bytes for a %d byte input, want under %d — the trim is not linear",
			allocated, len(hostile), limit)
	}
	if elapsed > 2*time.Second {
		t.Errorf("took %s, want well under 2s", elapsed)
	}
}

// 78 sites build an APIError directly rather than through the constructors —
// a provider parsing an upstream error body among them. Those never reach
// newAPIError, so redaction also happens where the response is written.
func TestWriteError_RedactsADirectlyConstructedError(t *testing.T) {
	// The shape parseGeminiError produces: the upstream's own message, which
	// can echo back a URL carrying the key.
	upstreamEcho := &APIError{
		Status:  http.StatusBadRequest,
		Type:    ErrTypeInvalidRequest,
		Code:    "provider_400",
		Message: "gemini error (HTTP 400): API key not valid: https://provider.invalid/v1?key=" + liveKey,
	}

	w := httptest.NewRecorder()
	WriteError(w, upstreamEcho)

	if w.Code != http.StatusBadRequest {
		t.Errorf("status = %d, want %d", w.Code, http.StatusBadRequest)
	}
	if strings.Contains(w.Body.String(), liveKey) {
		t.Errorf("the credential reached the response body:\n%s", w.Body.String())
	}
	// The diagnosis still has to survive.
	if !strings.Contains(w.Body.String(), "API key not valid") {
		t.Errorf("the upstream's message was lost:\n%s", w.Body.String())
	}
}

// A token can be the whole userinfo, with no password after it:
// https://TOKEN@host/... is how several providers and proxies take a key in a
// base_url. Only a present password was replaced, so the token went through.
func TestRedactCredentials_ATokenAsTheUserinfo(t *testing.T) {
	for _, in := range []string{
		`Post https://` + liveKey + `@host/v1/chat/completions: dial tcp: connection refused`,
		`GET "https://` + liveKey + `@host/v1/models": EOF`,
		`tried https://` + liveKey + `@a/v1 then https://` + liveKey + `@b/v1`,
	} {
		got := RedactCredentials(in)
		if strings.Contains(got, liveKey) {
			t.Errorf("the token in the userinfo survived:\n  in:  %s\n  out: %s", in, got)
		}
		if !strings.Contains(got, "host/v1") && !strings.Contains(got, "b/v1") {
			t.Errorf("the host and path were lost:\n%s", got)
		}
	}
}

// A user with a password keeps its user part, as before: the user names the
// account, the password is the credential.
func TestRedactCredentials_AUserWithAPasswordKeepsTheUser(t *testing.T) {
	got := RedactCredentials(`Post https://svc-account:` + liveKey + `@host/v1: boom`)
	want := `Post https://svc-account:REDACTED@host/v1: boom`
	if got != want {
		t.Errorf("got  %s\nwant %s", got, want)
	}
}

// A sensitive value with an invalid %-escape is dropped by u.Query(), so
// nothing looks changed and the raw query, key included, went out as written.
// When the query cannot be parsed there is no telling which part is the
// credential, so all of it goes.
func TestRedactCredentials_AQueryWithABadEscape(t *testing.T) {
	for _, in := range []string{
		`Post https://host/v1?key=` + liveKey + `%zz: boom`,
		`Post https://host/v1?alt=sse&key=` + liveKey + `%G1: boom`,
		`GET "https://host/v1?api_key=%` + liveKey + `": EOF`,
		`GET https://host/v1?token=` + liveKey + `&x=%zz`,
	} {
		got := RedactCredentials(in)
		if strings.Contains(got, liveKey) {
			t.Errorf("the key survived a query with a bad escape:\n  in:  %s\n  out: %s", in, got)
		}
		if !strings.Contains(got, "host/v1") {
			t.Errorf("the host and path were lost:\n%s", got)
		}
	}
}

// Credentials that overlap at their edges are removed whole, leaving no part
// of either in the output regardless of length or registration order.
func TestRedactSecrets_OverlappingCredentials(t *testing.T) {
	jsonQuoted := `json"edge-shared-mid`
	jsonBody, err := json.Marshal(map[string]string{"error": "bad key " + jsonQuoted + "-omega-tail"})
	if err != nil {
		t.Fatal(err)
	}

	tests := []struct {
		name     string
		message  string
		secrets  []string
		want     string
		mustDrop []string
	}{
		{
			name:     "equal length, first then second",
			message:  "upstream echoed alpha-one-shared-mid-omega-two in body",
			secrets:  []string{"alpha-one-shared-mid", "shared-mid-omega-two"},
			want:     "upstream echoed " + redacted + " in body",
			mustDrop: []string{"alpha-one", "shared-mid", "omega-two"},
		},
		{
			name:     "equal length, second then first",
			message:  "upstream echoed alpha-one-shared-mid-omega-two in body",
			secrets:  []string{"shared-mid-omega-two", "alpha-one-shared-mid"},
			want:     "upstream echoed " + redacted + " in body",
			mustDrop: []string{"alpha-one", "shared-mid", "omega-two"},
		},
		{
			name:     "longer first overlaps shorter second",
			message:  "upstream echoed longer-overlap-alpha-shared-mid-omega in body",
			secrets:  []string{"longer-overlap-alpha-shared-mid", "shared-mid-omega"},
			want:     "upstream echoed " + redacted + " in body",
			mustDrop: []string{"longer-overlap-alpha", "shared-mid", "-omega"},
		},
		{
			name:     "shorter first overlaps longer second",
			message:  "upstream echoed alpha-shared-mid-longer-omega-tail in body",
			secrets:  []string{"alpha-shared-mid", "shared-mid-longer-omega-tail"},
			want:     "upstream echoed " + redacted + " in body",
			mustDrop: []string{"alpha-", "shared-mid", "longer-omega-tail"},
		},
		{
			name:     "single-byte edge overlap",
			message:  "key edge-alpha-X-beta-edge1 rejected",
			secrets:  []string{"edge-alpha-X", "X-beta-edge1"},
			want:     "key " + redacted + " rejected",
			mustDrop: []string{"edge-alpha", "beta-edge1"},
		},
		{
			name:     "chain of three overlapping credentials",
			message:  "echoed chain-one-joinA-two-joinB-three-end here",
			secrets:  []string{"joinB-three-end", "chain-one-joinA", "joinA-two-joinB"},
			want:     "echoed " + redacted + " here",
			mustDrop: []string{"chain-one", "joinA", "-two-", "joinB", "three-end"},
		},
		{
			name:     "self-overlapping repeated credential",
			message:  "echoed rep1rep1rep1rep1 back",
			secrets:  []string{"rep1rep1rep1"},
			want:     "echoed " + redacted + " back",
			mustDrop: []string{"rep1"},
		},
		{
			name:     "multiple self-overlapping and separate occurrences",
			message:  "first rep1rep1rep1rep1 then rep1rep1rep1 and rep1rep1rep1rep1 end",
			secrets:  []string{"rep1rep1rep1"},
			want:     "first " + redacted + " then " + redacted + " and " + redacted + " end",
			mustDrop: []string{"rep1"},
		},
		{
			name:     "partial prefix fallback before later matches",
			message:  "aaabaaac then aaabaaaabaaac and aaaaabaaac",
			secrets:  []string{"aaabaaac"},
			want:     redacted + " then aaaba" + redacted + " and aa" + redacted,
			mustDrop: []string{"aaabaaac"},
		},
		{
			name:     "JSON-escaped credential overlapping another credential",
			message:  string(jsonBody),
			secrets:  []string{jsonQuoted, "shared-mid-omega-tail"},
			want:     `{"error":"bad key ` + redacted + `"}`,
			mustDrop: []string{`json\"edge`, "shared-mid", "omega-tail"},
		},
		{
			name:     "overlapping credentials containing replacement marker",
			message:  "bad lead-" + redacted + "-mid-tail here",
			secrets:  []string{"lead-" + redacted + "-mid", redacted + "-mid-tail"},
			want:     "bad " + redacted + " here",
			mustDrop: []string{"lead-", "-mid", "-tail"},
		},
		{
			name:     "replacement marker does not trigger another secret",
			message:  "bad synth-secret-1111-keep-me here",
			secrets:  []string{"synth-secret-1111", redacted + "-keep-me"},
			want:     "bad " + redacted + "-keep-me here",
			mustDrop: []string{"synth-secret-1111"},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := RedactSecrets(tc.message, tc.secrets...)
			if got != tc.want {
				t.Errorf("RedactSecrets = %q, want %q", got, tc.want)
			}
			for _, fragment := range tc.mustDrop {
				if strings.Contains(got, fragment) {
					t.Errorf("fragment %q survived redaction in %q", fragment, got)
				}
			}
		})
	}
}

// Registered provider credentials that overlap at their edges are removed
// whole from caller-facing error text and written HTTP error bodies.
func TestRedactForCaller_OverlappingConfiguredCredentials(t *testing.T) {
	left := "cfg-overlap-left-shared12"
	right := "shared12-cfg-overlap-right"
	AddConfigSecrets(left, right)

	upstream := "upstream error (HTTP 502): invalid key cfg-overlap-left-shared12-cfg-overlap-right for org"
	want := "upstream error (HTTP 502): invalid key " + redacted + " for org"

	if got := RedactForCaller(upstream); got != want {
		t.Errorf("RedactForCaller = %q, want %q", got, want)
	}
	if got := RedactSecrets(upstream); got != want {
		t.Errorf("RedactSecrets = %q, want %q", got, want)
	}

	w := httptest.NewRecorder()
	WriteError(w, &APIError{
		Status:  http.StatusBadGateway,
		Type:    ErrTypeUpstream,
		Code:    "provider_502",
		Message: upstream,
	})
	var resp ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decoding error body: %v", err)
	}
	if resp.Error.Message != want {
		t.Errorf("written error message = %q, want %q", resp.Error.Message, want)
	}
	for _, fragment := range []string{"cfg-overlap-left", "shared12", "cfg-overlap-right"} {
		if strings.Contains(w.Body.String(), fragment) {
			t.Errorf("fragment %q survived in response body: %s", fragment, w.Body.String())
		}
	}

	separate := "tried " + left + " and " + right
	wantSeparate := "tried " + redacted + " and " + redacted
	if got := RedactForCaller(separate); got != wantSeparate {
		t.Errorf("RedactForCaller(%q) = %q, want %q", separate, got, wantSeparate)
	}
}

// Repeated self-overlapping characters stay linear in input size.
func TestRedactSecrets_RepeatedOverlapLinear(t *testing.T) {
	secret := strings.Repeat("q", 1024)
	message := "prefix " + strings.Repeat("q", 65536) + " suffix"

	start := time.Now()
	got := RedactSecrets(message, secret)
	elapsed := time.Since(start)

	want := "prefix " + redacted + " suffix"
	if got != want {
		t.Errorf("RedactSecrets = %q, want %q", got, want)
	}
	if elapsed > 2*time.Second {
		t.Errorf("took %s, want well under 2s", elapsed)
	}
}

// A secret is also removed in the other JSON escape forms: an escaped slash
// and \uXXXX escapes for characters such as plus, equals and apostrophe.
func TestRedactSecrets_OtherJSONEscapeForms(t *testing.T) {
	secret := "ab+cd=ef'gh/ij-" + strings.Repeat("7", 8)
	u := `\` + "u"
	forms := []string{
		"ab+cd=ef'gh\\/ij-" + strings.Repeat("7", 8),
		"ab" + u + "002b" + "cd" + u + "003d" + "ef" + u + "0027" + "gh" + u + "002f" + "ij" + u + "002d" + strings.Repeat("7", 8),
		"ab" + u + "002B" + "cd" + u + "003D" + "ef" + u + "0027" + "gh" + u + "002F" + "ij" + u + "002D" + strings.Repeat("7", 8),
	}
	for _, form := range forms {
		msg := `{"error":"bad key ` + form + `"}`
		want := `{"error":"bad key ` + redacted + `"}`
		if got := RedactSecrets(msg, secret); got != want {
			t.Errorf("RedactSecrets(%q) = %q", msg, got)
		}
	}
}

// A serializer may spell each character its own way, so a secret is removed
// whatever mix of plain characters, escaped slashes and \uXXXX escapes (in
// either hex case, a surrogate pair included) a message holds, and a value
// that only looks like it is kept.
func TestRedactSecrets_MixedEscapeSpellings(t *testing.T) {
	secret := "ab+cd=ef'gh/ij-" + strings.Repeat("7", 8)
	emoji := "emoji-\U0001F600-credential-" + strings.Repeat("7", 8)
	u := `\` + "u"
	tail := "-" + strings.Repeat("7", 8)
	cases := []struct{ secret, form string }{
		{secret, "ab" + u + "002b" + "cd" + u + "003D" + "ef'gh/ij" + tail},
		{secret, "ab" + u + "002b" + "cd=ef" + u + "0027" + "gh\\/ij" + tail},
		{secret, "ab" + u + "002B" + "cd=ef" + u + "0027" + "gh/ij" + tail},
		{secret, "ab+cd" + u + "003d" + "ef'gh" + u + "002F" + "ij" + u + "002d" + strings.Repeat("7", 8)},
		{emoji, "emoji" + u + "002d" + u + "d83d" + u + "DE00-credential" + u + "002D" + strings.Repeat("7", 8)},
	}
	for _, c := range cases {
		msg := `{"error":"bad key ` + c.form + `"}`
		want := `{"error":"bad key ` + redacted + `"}`
		if got := RedactSecrets(msg, c.secret); got != want {
			t.Errorf("RedactSecrets(%q) = %q", msg, got)
		}
	}

	lookalike := `{"error":"bad key ab` + u + "002bcd=ef'gh/ij-" + strings.Repeat("7", 7) + `6"}`
	if got := RedactSecrets(lookalike, secret); got != lookalike {
		t.Errorf("a different value was changed: %q", got)
	}
}
