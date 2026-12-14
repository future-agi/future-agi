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
		{"a password in the host", `Post https://user:` + liveKey + `@host/v1: boom`, liveKey, "host/v1"},
		{"a quoted URL", `Post "https://host/v1?key=` + liveKey + `": boom`, liveKey, "host/v1"},
		{"a key beside a harmless param", `Post https://host/v1?alt=sse&key=` + liveKey, liveKey, "alt=REDACTED"},
		{"an AWS signed URL", `Get https://bucket.s3.amazonaws.com/c.json?X-Amz-Algorithm=AWS4&X-Amz-Credential=` + liveKey + `&X-Amz-Signature=` + liveKey + `&X-Amz-Security-Token=` + liveKey + `: boom`, liveKey, "X-Amz-Algorithm=REDACTED"},
		{"a GCS signed URL", `Get https://storage.googleapis.com/c.json?X-Goog-Credential=` + liveKey + `&X-Goog-Signature=` + liveKey + `: boom`, liveKey, "storage.googleapis.com"},
		{"a password in an unparseable URL", `parse "http://bob:` + liveKey + `@host:badport/x": invalid port`, liveKey, "invalid port"},
		{"a password in an unparseable URL with a query", `parse "http://bob:` + liveKey + `@host:badport/x?alt=sse": invalid port`, liveKey, "invalid port"},
		{"a password holding a slash", `parse "http://bob:` + liveKey + `/rest@host:8080/x": invalid port`, liveKey, "host:8080/x"},
		{"a password holding a question mark", `parse "http://bob:` + liveKey + `?rest@host:8080/x": invalid port`, liveKey, "invalid port"},
		{"a password holding a hash", `parse "http://bob:` + liveKey + `#rest@host:8080/x": invalid port`, liveKey, "invalid port"},
		{"two URLs in one message", `tried https://a/v1?key=` + liveKey + ` then https://b/v1?key=` + liveKey, liveKey, "https://b/v1"},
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

func TestRedactCredentials_DiagnosticURLs(t *testing.T) {
	for _, tc := range []struct{ input, want string }{
		{"https://sample-user@host/v1", "https://REDACTED@host/v1"},
		{"https://sample-user:sample-pass@host/v1", "https://REDACTED@host/v1"},
		{"https://host/v1?auth=first&other=second&auth=third", "https://host/v1?auth=REDACTED&auth=REDACTED&other=REDACTED"},
		{"https://host/v1#sample-fragment", "https://host/v1"},
		{"https://host:bad/v1#sample-fragment", "https://REDACTED/v1"},
		{"https://sample-user:sample/pass@host/v1", "https://REDACTED@host/v1"},
		{"https://sample-user:sample?pass@host/v1", "https://REDACTED"},
		{"https://sample-user:sample#pass@host/v1", "https://REDACTED"},
		{"https://sample-user:sample/pass@host/v1?alt=sse#frag", "https://REDACTED@host/v1?REDACTED"},
		{"https://sample,user@host/v1", "https://REDACTED@host/v1"},
		{"https://sample'user@host/v1", "https://REDACTED@host/v1"},
		{"Get 'https://host/v1?mode=one,two'three': retry", "Get 'https://host/v1?mode=REDACTED': retry"},
		{`Get "https://host/v1#one'two,three", then retry`, `Get "https://host/v1", then retry`},
		{"tried https://host/v1?q=one,two, then failed", "tried https://host/v1?q=REDACTED, then failed"},
	} {
		if got := RedactCredentials(tc.input); got != tc.want {
			t.Errorf("RedactCredentials(%q) = %q, want %q", tc.input, got, tc.want)
		}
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

// orgKey has no common key shape, so only its being named removes it.
var orgKey = "org-provider-credential-" + strings.Repeat("7", 16)

// A provider's error text can quote the caller's key outside any URL.
func TestRedactSecrets_RemovesANamedKey(t *testing.T) {
	for name, message := range map[string]string{
		"plain":          "anthropic error (HTTP 401): invalid x-api-key " + orgKey + " for this workspace",
		"in a JSON body": `{"error":{"message":"bad key \"` + orgKey + `\""}}`,
		"padded":         "key rejected: " + orgKey,
	} {
		got := RedactSecrets(message, " "+orgKey+"\n")
		if strings.Contains(got, orgKey) {
			t.Errorf("%s: the named key survived redaction", name)
		}
		if !strings.Contains(got, redacted) {
			t.Errorf("%s: no redaction marker in %q", name, strings.ReplaceAll(got, orgKey, "<key>"))
		}
	}
	// Without the name, nothing marks it as a credential.
	if got := RedactSecrets("key rejected: " + orgKey); !strings.Contains(got, orgKey) {
		t.Error("an unnamed value with no key shape was rewritten")
	}
}

func TestRedactSecrets_RemovesKeyShapedTokens(t *testing.T) {
	tail := strings.Repeat("Ab3", 12)
	for _, token := range []string{
		"sk-" + tail,
		"sk-proj-" + tail,
		"sk-ant-api03-" + tail,
		"AIza" + tail,
		"gsk_" + tail,
		"xai-" + tail,
		"pplx-" + tail,
		"hf_" + tail,
		"r8_" + tail,
		"nvapi-" + tail,
		"AKIA" + strings.Repeat("Z7", 8),
	} {
		got := RedactSecrets("provider error (HTTP 401): Incorrect API key provided: " + token + ". Check your key.")
		if strings.Contains(got, token) {
			t.Errorf("a token with prefix %q survived redaction", token[:4])
		}
		if !strings.Contains(got, "Incorrect API key provided") || !strings.Contains(got, "Check your key.") {
			t.Errorf("prefix %q: the diagnosis was lost: %q", token[:4], strings.ReplaceAll(got, token, "<key>"))
		}
	}

	bearer := "Bearer " + tail
	if got := RedactSecrets("upstream echoed Authorization: " + bearer); strings.Contains(got, tail) || !strings.Contains(got, "Bearer "+redacted) {
		t.Errorf("a bearer token survived redaction: %q", strings.ReplaceAll(got, tail, "<token>"))
	}
}

// A credential from the gateway's own provider config is removed from every
// message, with or without the request's own secrets named.
func TestRedactSecrets_RemovesConfiguredSecrets(t *testing.T) {
	configKey := "models-config-credential-" + strings.Repeat("4", 16)
	AddConfigSecrets(" "+configKey+"\n", "short", "")

	message := "azure error (HTTP 401): access denied due to invalid subscription key " + configKey
	for name, got := range map[string]string{
		"no named secrets": RedactSecrets(message),
		"named secrets":    RedactSecrets(message, orgKey),
	} {
		if strings.Contains(got, configKey) {
			t.Errorf("%s: the configured credential survived redaction", name)
		}
		if !strings.Contains(got, "invalid subscription key "+redacted) {
			t.Errorf("%s: the diagnosis was lost: %q", name, strings.ReplaceAll(got, configKey, "<key>"))
		}
	}
	if got := RedactSecrets("message about something short"); got != "message about something short" {
		t.Errorf("a too-short configured value was registered: %q", got)
	}
}

// Registration works out each configured secret's JSON-escaped form once, so
// redacting a message only replaces strings; a secret JSON leaves unchanged
// has no second form to look for.
func TestAddConfigSecrets_StoresTheEscapedFormOnce(t *testing.T) {
	plain := "registered-plain-credential-" + strings.Repeat("5", 16)
	quoted := `registered"quoted\credential-` + strings.Repeat("5", 16)
	AddConfigSecrets(plain, quoted)

	escaped, err := json.Marshal(quoted)
	if err != nil {
		t.Fatal(err)
	}
	wantEscaped := string(escaped[1 : len(escaped)-1])
	found := map[string]namedSecret{}
	for _, s := range registeredSecrets() {
		if s.raw == plain || s.raw == quoted {
			found[s.raw] = s
		}
	}
	if s, ok := found[plain]; !ok || s.escaped != "" {
		t.Errorf("plain secret registered=%v with a second form=%v", ok, s.escaped != "")
	}
	if s, ok := found[quoted]; !ok || s.escaped != wantEscaped {
		t.Errorf("quoted secret registered=%v with its escaped form=%v", ok, s.escaped == wantEscaped)
	}
	if got := RedactForCaller("body " + wantEscaped + " and " + plain); got != "body "+redacted+" and "+redacted {
		t.Errorf("RedactForCaller = %q", strings.NewReplacer(wantEscaped, "<quoted>", plain, "<plain>").Replace(got))
	}
}

// Of two secrets where one begins the other, the longer is removed whole,
// whichever order they are named in.
func TestRedactSecrets_LongerSecretFirst(t *testing.T) {
	short := "shared-prefix-credential-" + strings.Repeat("1", 8)
	long := short + "-tail-" + strings.Repeat("2", 8)

	got := RedactSecrets("tried "+long+" then "+short, short, long)
	if strings.Contains(got, "-tail-") {
		t.Errorf("the longer secret's tail survived redaction: %q", got)
	}
	if got != "tried "+redacted+" then "+redacted {
		t.Errorf("RedactSecrets = %q", got)
	}
}

// A secret quoted inside a JSON body appears in its escaped form.
func TestRedactSecrets_RemovesAJSONEscapedSecret(t *testing.T) {
	secret := `quote"and\backslash-credential-` + strings.Repeat("3", 8)
	body, err := json.Marshal(map[string]string{"message": "bad key " + secret})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(body), secret) {
		t.Fatal("the test secret is not escaped in JSON")
	}

	got := RedactSecrets(string(body), secret)
	if strings.Contains(got, `quote\"and\\backslash-credential`) {
		t.Errorf("the escaped secret survived redaction: %s", got)
	}
	if !strings.Contains(got, "bad key "+redacted) {
		t.Errorf("the diagnosis was lost: %s", got)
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

// In an upstream's JSON-escaped text a key can follow an escape such as \n,
// whose letter would otherwise read as part of the key.
func TestRedactSecrets_KeyAfterAJSONEscape(t *testing.T) {
	tail := strings.Repeat("Ab3", 12)
	// A double quote as JSON writes it in escaped form: backslash, u, 0022.
	unicodeQuote := `\` + "u" + "0022"
	for _, message := range []string{
		`{"error":"invalid key:\nsk-proj-` + tail + `"}`,
		`{"error":"invalid key:\tsk-proj-` + tail + `"}`,
		`{"error":"invalid key ` + unicodeQuote + `sk-proj-` + tail + unicodeQuote + `"}`,
		`{"error":"echoed:\nBearer ` + tail + `"}`,
	} {
		got := RedactSecrets(message)
		if strings.Contains(got, tail) {
			t.Errorf("a token after an escape survived redaction: %q", strings.ReplaceAll(got, tail, "<key>"))
		}
		if !strings.Contains(got, redacted) {
			t.Errorf("no redaction marker in %q", got)
		}
	}
	// The character before the key is kept.
	if got := RedactSecrets(`(sk-proj-` + tail + `)`); got != "("+redacted+")" {
		t.Errorf("RedactSecrets = %q, want the surrounding characters kept", got)
	}
}

// Bearer tokens in base64url, JWTs included, are removed whole wherever
// their underscores fall.
func TestRedactSecrets_BearerTokenWithUnderscores(t *testing.T) {
	for _, token := range []string{
		"ab_" + strings.Repeat("Cd3", 8),
		strings.Repeat("Ef4", 8) + "_" + strings.Repeat("Gh5", 4),
		"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJl_dGVzdA-x",
		"ya29.a0AfB_" + strings.Repeat("Jk6", 10),
		strings.Repeat("Mn7", 6) + "_" + strings.Repeat("Pq8", 6) + "_x",
	} {
		got := RedactSecrets("upstream echoed Authorization: Bearer " + token + " back")
		if got != "upstream echoed Authorization: Bearer "+redacted+" back" {
			t.Errorf("RedactSecrets = %q", strings.ReplaceAll(got, token, "<token>"))
		}
	}
}

// RedactSecrets keeps what RedactCredentials removes from URLs.
func TestRedactSecrets_StillRedactsURLs(t *testing.T) {
	got := RedactSecrets(`Post https://host/v1?key=` + liveKey + `: boom`)
	if strings.Contains(got, liveKey) {
		t.Error("the URL credential survived")
	}
	if !strings.Contains(got, "host/v1") {
		t.Errorf("the URL was lost: %s", got)
	}
}

func TestRedactSecrets_LeavesOrdinaryMessagesAlone(t *testing.T) {
	for _, in := range []string{
		"provider error (HTTP 429): rate limit reached, retry in 30s",
		"model gpt-4o is not configured for this provider",
		"anthropic error (HTTP 400): messages.0.content: field required",
		"task-scheduler-component-for-the-batch-queue failed",
		"Incorrect API key provided: sk-proj-****abcd",
	} {
		if got := RedactSecrets(in, "short"); got != in {
			t.Errorf("message was rewritten:\n  in:  %s\n  out: %s", in, got)
		}
	}
}

// A request's recorded error drops the provider credentials registered for
// it; a decision's stays code and status only; a pooled context forgets them.
func TestRequestContext_LoggedErrorRemovesRegisteredSecrets(t *testing.T) {
	rc := AcquireRequestContext()
	rc.AddLogSecrets(orgKey, orgKey, "short", "")
	if len(rc.logSecrets) != 1 {
		t.Fatalf("registered %d secrets, want 1", len(rc.logSecrets))
	}

	err := &APIError{Status: 401, Type: ErrTypeAuthentication, Code: "provider_authentication_error", Message: "invalid x-api-key " + orgKey}
	got := rc.LoggedError(err)
	if strings.Contains(got, orgKey) {
		t.Error("the registered key reached the logged error")
	}
	if !strings.Contains(got, "provider_authentication_error") || !strings.Contains(got, "invalid x-api-key") {
		t.Errorf("the logged error lost its detail: %q", strings.ReplaceAll(got, orgKey, "<key>"))
	}
	if got := rc.RedactForLog(err.Message); strings.Contains(got, orgKey) {
		t.Error("the registered key reached the redacted message")
	}

	rc.EndpointType = "decision"
	if got := rc.LoggedError(err); got != "provider_authentication_error: Unauthorized" {
		t.Errorf("decision logged error = %q", strings.ReplaceAll(got, orgKey, "<key>"))
	}

	buf := rc.logSecrets
	rc.Release()
	if buf[0] != "" {
		t.Error("a released context's buffer still holds a secret")
	}
	next := AcquireRequestContext()
	defer next.Release()
	if len(next.logSecrets) != 0 {
		t.Error("a reused context starts with secrets")
	}
}

// An error body never carries a credential from the gateway's own provider
// config, verbatim or JSON-escaped, while the rest of the upstream's text,
// a key-shaped token of the caller's included, reaches the caller unchanged.
func TestWriteError_RemovesConfiguredCredential(t *testing.T) {
	configKey := "caller-facing-config-credential-" + strings.Repeat("6", 16)
	escapedKey := `config"credential\` + strings.Repeat("7", 16)
	AddConfigSecrets(configKey, escapedKey)
	callerKey := "sk-proj-" + strings.Repeat("Cd8", 10)

	escapedJSON, err := json.Marshal(escapedKey)
	if err != nil {
		t.Fatal(err)
	}
	escapedForm := string(escapedJSON[1 : len(escapedJSON)-1])
	upstream := "azure error (HTTP 401): invalid subscription key " + configKey +
		"; body " + escapedForm + "; request key " + callerKey

	w := httptest.NewRecorder()
	WriteError(w, &APIError{Status: http.StatusUnauthorized, Type: ErrTypeAuthentication, Code: "provider_401", Message: upstream})

	var resp ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decoding the error body: %v", err)
	}
	want := "azure error (HTTP 401): invalid subscription key " + redacted +
		"; body " + redacted + "; request key " + callerKey
	if got := resp.Error.Message; got != want {
		t.Errorf("message = %q, want %q", strings.NewReplacer(configKey, "<config>", escapedForm, "<config>").Replace(got), want)
	}

	if got := RedactForCaller(upstream); got != want {
		t.Errorf("RedactForCaller = %q, want %q", strings.NewReplacer(configKey, "<config>", escapedForm, "<config>").Replace(got), want)
	}
	if got := newAPIError(http.StatusBadGateway, ErrTypeUpstream, "provider_502", upstream).Message; got != want {
		t.Errorf("constructed message = %q, want %q", strings.NewReplacer(configKey, "<config>", escapedForm, "<config>").Replace(got), want)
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
