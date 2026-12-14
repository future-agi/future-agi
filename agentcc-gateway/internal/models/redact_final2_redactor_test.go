package models

import (
	"runtime"
	"strings"
	"testing"
	"time"
)

// A base_url whose password holds a "/", "?", space, quote or backslash
// does not parse, and Go's error quotes it. The authority net/url reads ends
// at the "/" or "?" (or the URL walk ended at the space or quote), so no "@"
// was seen and the password went out as written; Go also repeats the
// password's front as the port it could not read.
func TestRedactFinal2_PasswordThatEndsTheAuthority(t *testing.T) {
	runRedactCases(t, []redactCase{
		{name: "slash in the password",
			in:      `creating request: parse "https://svc:SYNTHPW2301/slash@provider.invalid/v1/chat/completions": invalid port ":SYNTHPW2301" after host`,
			want:    `creating request: parse "https://svc:REDACTED@provider.invalid/v1/chat/completions": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHPW2301", "slash"}},
		{name: "question mark in the password",
			in:      `creating responses request: parse "https://svc:SYNTHPW2302?qs@provider.invalid/v1/responses": invalid port ":SYNTHPW2302" after host`,
			want:    `creating responses request: parse "https://svc:REDACTED@provider.invalid/v1/responses": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHPW2302"}},
		{name: "space in the password",
			in:      `creating request: parse "https://svc:SYNTH PW2303@provider.invalid/v1/chat/completions": net/url: invalid userinfo`,
			want:    `creating request: parse "https://svc:REDACTED@provider.invalid/v1/chat/completions": net/url: invalid userinfo`,
			secrets: []string{"PW2303"}},
		{name: "quote in the password",
			in:      `parse "https://svc:SYNTH\"PW2304@provider.invalid/v1": net/url: invalid userinfo`,
			want:    `parse "https://svc:REDACTED@provider.invalid/v1": net/url: invalid userinfo`,
			secrets: []string{"PW2304"}},
		{name: "backslash in the password",
			in:      `parse "https://svc:SYNTH\\PW2305@provider.invalid/v1": net/url: invalid userinfo`,
			want:    `parse "https://svc:REDACTED@provider.invalid/v1": net/url: invalid userinfo`,
			secrets: []string{"PW2305"}},
		{name: "quote in a user-only token",
			in:      `parse "https://SYNTH\"TOK2306@provider.invalid/v1": net/url: invalid userinfo`,
			want:    `parse "https://REDACTED@provider.invalid/v1": net/url: invalid userinfo`,
			secrets: []string{"TOK2306"}},
		{name: "slash and a bad escape in the password",
			in:      `parse "https://svc:SYNTHPW2307/a%zz@provider.invalid/v1": invalid port ":SYNTHPW2307" after host`,
			want:    `parse "https://svc:REDACTED@provider.invalid/v1": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHPW2307"}},
		{name: "control: a port that is not a number keeps its text",
			in:   `parse "https://svc:SYNTHPW2308@provider.invalid:abc/v1": invalid port ":abc" after host`,
			want: `parse "https://svc:REDACTED@provider.invalid:abc/v1": invalid port ":abc" after host`},
		{name: "control: an @ in a Vertex model path",
			in:   `Post "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/publishers/anthropic/models/claude-sonnet@20240620:streamRawPredict": EOF`,
			want: `Post "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/publishers/anthropic/models/claude-sonnet@20240620:streamRawPredict": EOF`},
		{name: "control: an @ in a path after a numeric port",
			in:   `Get "https://provider.invalid:8443/v1/models/m@2024": EOF`,
			want: `Get "https://provider.invalid:8443/v1/models/m@2024": EOF`},
		{name: "control: an address after a quoted URL in prose",
			in:   `"see https://provider.invalid and mail ops@provider.invalid"`,
			want: `"see https://provider.invalid and mail ops@provider.invalid"`},
		{name: "control: a colon and an address in quoted prose",
			in:   `"https://provider.invalid: contact ops@provider.invalid"`,
			want: `"https://provider.invalid: contact ops@provider.invalid"`},
	})
}

// An upstream error body that was a JSON string inside another JSON body is
// escaped twice: https:\\/\\/... and \\u0026. Neither was read as a URL.
func TestRedactFinal2_DoublyEscapedURL(t *testing.T) {
	runRedactCases(t, []redactCase{
		{name: "password behind twice-escaped slashes",
			in:      `{"error":"{\"message\":\"GET https:\\/\\/u:SYNTHPW2401@provider.invalid\\/ failed\"}"}`,
			want:    `{"error":"{\"message\":\"GET https:\\/\\/u:REDACTED@provider.invalid\\/ failed\"}"}`,
			secrets: []string{"SYNTHPW2401"}},
		{name: "key behind a twice-escaped ampersand",
			in:      `{"error":"{\"message\":\"GET https://provider.invalid/v1?alt=sse\\u0026key=SYNTHQK2402 failed\"}"}`,
			want:    `{"error":"{\"message\":\"GET https://provider.invalid/v1?alt=sse\\u0026key=REDACTED failed\"}"}`,
			secrets: []string{"SYNTHQK2402"}},
		{name: "one literal and one escaped slash",
			in:      `{"error":"GET https:/\/u:SYNTHPW2403@provider.invalid/ failed"}`,
			want:    `{"error":"GET https:/\/u:REDACTED@provider.invalid/ failed"}`,
			secrets: []string{"SYNTHPW2403"}},
		{name: "twice unicode-escaped slashes and a sig",
			in:      `{"e":"{\"m\":\"https:\\u002f\\u002fprovider.invalid\\u002fv1?sig=SYNTHSG2404\"}"}`,
			want:    `{"e":"{\"m\":\"https:\\u002f\\u002fprovider.invalid\\u002fv1?sig=REDACTED\"}"}`,
			secrets: []string{"SYNTHSG2404"}},
		{name: "control: a doubly escaped URL without a credential",
			in:   `{"error":"{\"message\":\"see https:\\/\\/provider.invalid\\/v1?alt=sse\\u0026page=2\"}"}`,
			want: `{"error":"{\"message\":\"see https:\\/\\/provider.invalid\\/v1?alt=sse\\u0026page=2\"}"}`},
		{name: "control: a two-backslash path",
			in:   `{"path":"C:\\/tmp\\/key=x"}`,
			want: `{"path":"C:\\/tmp\\/key=x"}`},
	})
}

// A ',', a quote or a tab inside an earlier query value ended the URL, so a
// credential parameter after it was never read as part of the query.
func TestRedactFinal2_QueryGoesOnPastACommaQuoteOrTab(t *testing.T) {
	runRedactCases(t, []redactCase{
		{name: "comma in an earlier value",
			in:      `Get "https://provider.invalid/o?fields=id,name&key=SYNTHQK2501": dial tcp: lookup provider.invalid: no such host`,
			want:    `Get "https://provider.invalid/o?fields=id,name&key=REDACTED": dial tcp: lookup provider.invalid: no such host`,
			secrets: []string{"SYNTHQK2501"}},
		{name: "quotes in an earlier value",
			in:      `could not fetch https://provider.invalid/o?q='x'&key=SYNTHQK2502 for image_url`,
			want:    `could not fetch https://provider.invalid/o?q='x'&key=REDACTED for image_url`,
			secrets: []string{"SYNTHQK2502"}},
		{name: "tab in an earlier value",
			in: "could not fetch https://provider.invalid/o?a=1\t&api_key=SYNTHAK2503 rejected",
			// A tab is a control byte, so net/url cannot read the URL and its
			// whole query goes (fail closed).
			want:    "could not fetch https://provider.invalid/o?REDACTED rejected",
			secrets: []string{"SYNTHAK2503"}},
		{name: "comma before an escaped ampersand",
			in:      `{"message":"https:\/\/provider.invalid\/o?fields=a,b\u0026access_token=SYNTHAT2504"}`,
			want:    `{"message":"https:\/\/provider.invalid\/o?fields=a,b\u0026access_token=REDACTED"}`,
			secrets: []string{"SYNTHAT2504"}},
		{name: "comma in a user-only token",
			in:      `Post https://SYNTH,TOK2505@provider.invalid/v1: EOF`,
			want:    `Post https://REDACTED@provider.invalid/v1: EOF`,
			secrets: []string{"TOK2505"}},
		{name: "a comma that ends the sentence",
			in:      `tried https://provider.invalid/v1?key=SYNTHQK2506, retrying`,
			want:    `tried https://provider.invalid/v1?key=REDACTED, retrying`,
			secrets: []string{"SYNTHQK2506"}},
		{name: "control: commas between URLs",
			in:   `see https://provider.invalid/o?a=1, and https://provider.invalid/p?b=2.`,
			want: `see https://provider.invalid/o?a=1, and https://provider.invalid/p?b=2.`},
		{name: "control: a comma in a value without a credential",
			in:   `fetch https://provider.invalid/o?fields=a,b&page=2 failed`,
			want: `fetch https://provider.invalid/o?fields=a,b&page=2 failed`},
		{name: "control: a comma after a host then an address",
			in:   `https://provider.invalid, then ops@provider.invalid`,
			want: `https://provider.invalid, then ops@provider.invalid`},
	})
}

// A credential in the fragment, under a name not on the list, or in a URL
// held in a query value (as written or %-encoded) went out as written.
func TestRedactFinal2_FragmentsNamesAndNestedURLs(t *testing.T) {
	runRedactCases(t, []redactCase{
		{name: "access_token in the fragment",
			in:      `rejected fetching https://provider.invalid/cb#access_token=SYNTHAT2601&token_type=bearer`,
			want:    `rejected fetching https://provider.invalid/cb#access_token=REDACTED&token_type=bearer`,
			secrets: []string{"SYNTHAT2601"}},
		{name: "a token behind a client-side route",
			in:      `rejected fetching https://provider.invalid/app#/cb?id_token=SYNTHIT2602&state=s1`,
			want:    `rejected fetching https://provider.invalid/app#/cb?id_token=REDACTED&state=s1`,
			secrets: []string{"SYNTHIT2602"}},
		{name: "percent-encoded name in the fragment",
			in:      `rejected fetching https://provider.invalid/cb#%6Bey=SYNTHQK2603`,
			want:    `rejected fetching https://provider.invalid/cb#%6Bey=REDACTED`,
			secrets: []string{"SYNTHQK2603"}},
		{name: "percent-encoded name in the query",
			in:      `rejected fetching https://provider.invalid/cb?%6Bey=SYNTHQK2604`,
			want:    `rejected fetching https://provider.invalid/cb?%6Bey=REDACTED`,
			secrets: []string{"SYNTHQK2604"}},
		{name: "a URL with a password in a query value",
			in:      `rejected fetching https://gw.invalid/cb?next=https://u:SYNTHPW2605@provider.invalid/&s=1`,
			want:    `rejected fetching https://gw.invalid/cb?next=https://u:REDACTED@provider.invalid/&s=1`,
			secrets: []string{"SYNTHPW2605"}},
		{name: "a percent-encoded URL with a password in a query value",
			in:      `rejected fetching https://gw.invalid/cb?next=https%3A%2F%2Fu%3ASYNTHPW2606%40provider.invalid%2F`,
			want:    `rejected fetching https://gw.invalid/cb?next=https%3A%2F%2Fu%3AREDACTED%40provider.invalid%2F`,
			secrets: []string{"SYNTHPW2606"}},
		{name: "a percent-encoded URL with a key in a query value",
			in:      `rejected fetching https://gw.invalid/cb?next=https%3A%2F%2Fprovider.invalid%2Fv1%3Fkey%3DSYNTHQK2607&s=1`,
			want:    `rejected fetching https://gw.invalid/cb?next=https%3A%2F%2Fprovider.invalid%2Fv1%3Fkey%3DREDACTED&s=1`,
			secrets: []string{"SYNTHQK2607"}},
		{name: "signed URL and OAuth names",
			in: `rejected fetching https://provider.invalid/b/o?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Security-Token=SYNTHST2608&X-Amz-Signature=SYNTHSG2608` +
				`&X-Goog-Signature=SYNTHGS2608&client_secret=SYNTHCS2608&refresh_token=SYNTHRT2608&private_token=SYNTHPT2608&jwt=SYNTHJW2608 expired`,
			want: `rejected fetching https://provider.invalid/b/o?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Security-Token=REDACTED&X-Amz-Signature=REDACTED` +
				`&X-Goog-Signature=REDACTED&client_secret=REDACTED&refresh_token=REDACTED&private_token=REDACTED&jwt=REDACTED expired`,
			secrets: []string{"SYNTH"}},
		{name: "control: a fragment that is not parameters",
			in:   `see https://provider.invalid/docs#section-2 for details`,
			want: `see https://provider.invalid/docs#section-2 for details`},
		{name: "control: a route fragment without a credential",
			in:   `see https://provider.invalid/app#/cb?state=s1&page=2`,
			want: `see https://provider.invalid/app#/cb?state=s1&page=2`},
		{name: "control: nested URLs without a credential",
			in:   `see https://gw.invalid/cb?next=https://provider.invalid/done&back=https%3A%2F%2Fprovider.invalid%2Fhome`,
			want: `see https://gw.invalid/cb?next=https://provider.invalid/done&back=https%3A%2F%2Fprovider.invalid%2Fhome`},
	})
}

// The lookaheads past a comma, a quoted URL and URLs nested in URLs read a
// caller's text: each must stay linear.
func TestRedactFinal2_HostileInputStaysLinear(t *testing.T) {
	for name, hostile := range map[string]string{
		"commas":          "model https://host/v1?key=SYNTHQK2701" + strings.Repeat(",", 131072) + " not found",
		"comma URLs":      strings.Repeat("https://h/?a=1,", 20000) + "&key=SYNTHQK2702",
		"unclosed quotes": `"https://` + strings.Repeat(`"https://x@y `, 20000) + "key=SYNTHQK2703",
		"nested URLs":     strings.Repeat("https://h/?a=", 20000) + "x&key=SYNTHQK2704",
		"authority comma": "https://" + strings.Repeat("a,", 65536) + "@h/?key=SYNTHQK2705",
	} {
		t.Run(name, func(t *testing.T) {
			var before, after runtime.MemStats
			runtime.GC()
			runtime.ReadMemStats(&before)
			start := time.Now()
			RedactCredentials(hostile)
			elapsed := time.Since(start)
			runtime.ReadMemStats(&after)
			if allocated := after.TotalAlloc - before.TotalAlloc; allocated > 64<<20 {
				t.Errorf("allocated %d bytes for a %d byte input", allocated, len(hostile))
			}
			if elapsed > 2*time.Second {
				t.Errorf("took %s, want well under 2s", elapsed)
			}
		})
	}
}
