package models

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

// Pieces of a userinfo written without percent-encoding. Each is long and
// appears nowhere else, so finding one in any output means it came from the
// URL.
const (
	userinfoFirst  = "firstHalfQ7m2x9k4"
	userinfoSecond = "secondHalfR8n3y1j5"
	userinfoDigits = "739182645073"
	userinfoHost   = "vector-host.example.test"
)

// ambiguousUserinfo is a URL whose userinfo has no clean split from the rest
// of it, and the pieces of that userinfo.
type ambiguousUserinfo struct {
	name      string
	url       string
	fragments []string
}

func ambiguousUserinfoURLs() []ambiguousUserinfo {
	host := "@" + userinfoHost + "/v1"
	both := []string{userinfoFirst, userinfoSecond}
	digits := []string{userinfoDigits, userinfoSecond}
	return []ambiguousUserinfo{
		{"a space in the password", "http://vecuser:" + userinfoFirst + " " + userinfoSecond + host, both},
		{"a slash in the password", "http://vecuser:" + userinfoFirst + "/" + userinfoSecond + host, both},
		{"a question mark in the user", "http://" + userinfoFirst + "?" + userinfoSecond + host, both},
		{"digits and a hash", "http://vecuser:" + userinfoDigits + "#" + userinfoSecond + host, digits},
		{"digits and a slash", "http://vecuser:" + userinfoDigits + "/" + userinfoSecond + host, digits},
		{"digits and a question mark", "http://vecuser:" + userinfoDigits + "?" + userinfoSecond + host, digits},
		{"two at signs", "http://vecuser:" + userinfoFirst + "@" + userinfoSecond + "/rest" + host, both},
	}
}

// queryBeforeLastAt reports whether a '?' or '#' comes before the last '@'
// after the scheme. Such a URL is redacted whole, host included, since the '@'
// may sit inside a query or fragment value.
func queryBeforeLastAt(raw string) bool {
	_, rest, ok := strings.Cut(raw, "://")
	if !ok {
		return false
	}
	q, at := strings.IndexAny(rest, "?#"), strings.LastIndexByte(rest, '@')
	return q >= 0 && q < at
}

// A query value holding an '@' does not end the query's redaction: every
// credential after it is removed, for the logs and for the caller.
func TestRedactCredentials_QueryValueWithAtSign(t *testing.T) {
	token := "querytok" + strings.Repeat("Q7", 8)
	raw := "https://agent.example/rpc?tenant=svc@corp.example&tok=" + token
	forms := map[string]string{
		"the URL":        RedactCredentials(raw),
		"a message":      RedactCredentials("Post " + raw + ": connection refused"),
		"a logged error": RedactSecrets("Post \"" + raw + "\": connection refused"),
		"a caller error": RedactForCaller("Post \"" + raw + "\": connection refused"),
	}
	for where, got := range forms {
		if strings.Contains(got, token) {
			t.Errorf("%s kept the query credential: %s", where, strings.ReplaceAll(got, token, "<token>"))
		}
	}
}

// A fragment value holding an '@' is redacted like a query value: nothing of
// the credentials after it is kept.
func TestRedactCredentials_FragmentValueWithAtSign(t *testing.T) {
	token := "fragtok" + strings.Repeat("F6", 8)
	raw := "https://agent.example/rpc#tenant=svc@corp.example&access_token=" + token
	for where, got := range map[string]string{
		"the URL":        RedactCredentials(raw),
		"a caller error": RedactForCaller("Post \"" + raw + "\": connection refused"),
	} {
		if strings.Contains(got, token) {
			t.Errorf("%s kept the fragment credential: %s", where, strings.ReplaceAll(got, token, "<token>"))
		}
	}
}

// A misread host is found after the "->" of a SOCKS dial error, in plain text
// and in its JSON-escaped form, and a host holding '<' or '>' is matched whole.
func TestRemoveMisreadUserinfo_SOCKSAndEscapedForms(t *testing.T) {
	pieces := map[string]bool{"misreadhost": true, "tok<en>x": true}
	cause := "socks connect tcp 192.0.2.1:1080->misreadhost:80: unknown error"
	escaped, err := json.Marshal(map[string]string{"error": cause})
	if err != nil {
		t.Fatal(err)
	}
	for where, msg := range map[string]string{
		"plain":        cause,
		"JSON-escaped": string(escaped),
		"angle host":   "dial tcp: lookup tok<en>x: no such host",
		"in markup":    "said <b>misreadhost</b> and x<misreadhost>",
	} {
		got := removeMisreadUserinfo(msg, pieces)
		if strings.Contains(got, "misreadhost") || strings.Contains(got, "tok<en>x") {
			t.Errorf("%s kept the misread host: %s", where, got)
		}
	}
}

// A long chain of "->" is read in time that grows with its length, and its
// text is kept.
func TestRemoveMisreadUserinfo_LongArrowChainStaysLinear(t *testing.T) {
	pieces := map[string]bool{"pass->word": true, "misreadhost": true}
	chain := strings.Repeat("a->", 200000) + "a"
	msg := "lookup " + chain + " then misreadhost"
	start := time.Now()
	got := removeMisreadUserinfo(msg, pieces)
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("a long \"->\" chain took %s", elapsed)
	}
	want := "lookup " + chain + " then " + redacted
	if got != want {
		t.Errorf("chain text changed: got %d bytes, want %d", len(got), len(want))
	}
}

// A piece as long as a hundred thousand bytes, with a word that holds tens of
// thousands of "->" and a long run of closing brackets after it, is read in
// time that grows with the message, not with the square of it.
func TestRemoveMisreadUserinfo_LongPieceAndTrailingRunStayLinear(t *testing.T) {
	long := "x->" + strings.Repeat("h", 100000)
	pieces := map[string]bool{long: true, "misreadhost": true}
	chain := strings.Repeat("a->", 30000) + "a"
	run := strings.Repeat(")", 100000)
	msg := "lookup " + chain + run + " then misreadhost"
	start := time.Now()
	got := removeMisreadUserinfo(msg, pieces)
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("a long arrow chain with a long piece took %s", elapsed)
	}
	if want := "lookup " + chain + run + " then " + redacted; got != want {
		t.Errorf("text changed: got %d bytes, want %d", len(got), len(want))
	}
	if got := removeMisreadUserinfo("see ("+long+") end", pieces); got != "see ("+redacted+") end" {
		t.Errorf("the long piece was kept: %d bytes", len(got))
	}
}

// A host that holds "->" is removed inside markup, and when the '>' of the
// arrow is written as an HTML entity; the entity is kept where nothing is
// removed.
func TestRemoveMisreadUserinfo_ArrowHostInMarkupAndEscapedArrow(t *testing.T) {
	pieces := map[string]bool{"pass->word": true, "misreadhost": true}
	for _, c := range [][2]string{
		{"said <b>pass->word</b>", "said <b>" + redacted + "</b>"},
		{"said <b>(pass-&gt;word)</b>", "said <b>(" + redacted + ")</b>"},
		{"said pass-&gt;word.", "said " + redacted + "."},
		{"proxy 192.0.2.1:1080-&gt;misreadhost", "proxy 192.0.2.1:1080-&gt;" + redacted},
		{"other a-&gt;b and c->d", "other a-&gt;b and c->d"},
	} {
		if got := removeMisreadUserinfo(c[0], pieces); got != c[1] {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want %q", c[0], got, c[1])
		}
	}
}

// A misread host that holds "->", or that sits in markup with punctuation
// after it, is removed; the text around it is kept.
func TestRemoveMisreadUserinfo_ArrowHostAndMarkupPunctuation(t *testing.T) {
	pieces := map[string]bool{"pass->word": true, "misreadhost": true}
	for _, c := range [][2]string{
		{"lookup pass->word: no such host", "lookup " + redacted + ": no such host"},
		{"said <i>misreadhost,</i> twice", "said <i>" + redacted + ",</i> twice"},
		{"socks 192.0.2.1:1080->misreadhost", "socks 192.0.2.1:1080->" + redacted},
	} {
		if got := removeMisreadUserinfo(c[0], pieces); got != c[1] {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want %q", c[0], got, c[1])
		}
	}
}

// assertNoUserinfo fails when text holds any of fragments.
func assertNoUserinfo(t *testing.T, where, text string, fragments []string) {
	t.Helper()
	for _, fragment := range fragments {
		if strings.Contains(text, fragment) {
			t.Errorf("%s kept part of the userinfo: %s", where, strings.ReplaceAll(text, fragment, "<userinfo>"))
		}
	}
}

// A userinfo with no clean split from the rest of the URL is removed whole
// wherever the URL appears: on its own, in a message, quoted by a failed
// request, inside a JSON body, and in the error a URL that does not parse
// gives. That holds for what the gateway logs and for what the caller reads,
// a 502 body included, and the host is kept.
func TestRedactCredentials_AmbiguousUserinfo(t *testing.T) {
	for _, v := range ambiguousUserinfoURLs() {
		t.Run(v.name, func(t *testing.T) {
			requestErr := (&url.Error{Op: "Post", URL: v.url, Err: errors.New("dial tcp: connection refused")}).Error()
			jsonBody, err := json.Marshal(map[string]string{"error": requestErr})
			if err != nil {
				t.Fatal(err)
			}
			forms := map[string]string{
				"the URL":             RedactCredentials(v.url),
				"a message":           RedactCredentials("Post " + v.url + ": connection refused"),
				"a logged message":    RedactSecrets("Post " + v.url + ": connection refused"),
				"a request error":     RedactCredentials(requestErr),
				"a logged error":      RedactSecrets(requestErr),
				"an echoed JSON body": RedactForCaller(string(jsonBody)),
			}
			for where, got := range forms {
				assertNoUserinfo(t, where, got, v.fragments)
				if !queryBeforeLastAt(v.url) && !strings.Contains(got, userinfoHost) {
					t.Errorf("%s lost the host: %s", where, got)
				}
			}

			w := httptest.NewRecorder()
			WriteError(w, ErrUpstreamProvider(0, "provider request failed: "+requestErr))
			if w.Code != http.StatusBadGateway {
				t.Errorf("status = %d, want %d", w.Code, http.StatusBadGateway)
			}
			assertNoUserinfo(t, "the 502 body", w.Body.String(), v.fragments)

			// Only some of these fail to parse; the error of each that does
			// quotes the URL, and can quote a piece of it on its own.
			if _, parseErr := http.NewRequest(http.MethodPost, v.url, nil); parseErr != nil {
				assertNoUserinfo(t, "a logged parse error", RedactSecrets(parseErr.Error()), v.fragments)
				parseBody := httptest.NewRecorder()
				WriteError(parseBody, ErrInternal("creating request: "+parseErr.Error()))
				assertNoUserinfo(t, "the parse error body", parseBody.Body.String(), v.fragments)
			}
		})
	}
}

// When a URL with no clean userinfo split still parses, a failed request to it
// names what url.Parse took for the host or the port outside the URL, and
// either can be a piece of the userinfo. Neither is shown, in what the
// gateway logs or in what the caller reads, and the real host is kept.
func TestRedactCredentials_MisreadUserinfoInCause(t *testing.T) {
	checked := 0
	for _, v := range ambiguousUserinfoURLs() {
		u, err := url.Parse(v.url)
		if err != nil {
			continue
		}
		checked++
		t.Run(v.name, func(t *testing.T) {
			causes := []string{
				fmt.Sprintf("dial tcp: lookup %s: no such host", u.Hostname()),
				fmt.Sprintf("dial tcp: lookup %s on 192.0.2.53:53: no such host", u.Hostname()),
				fmt.Sprintf("dial tcp %s: connect: connection refused", u.Host),
				fmt.Sprintf("tls: failed to verify certificate: x509: certificate is not valid for %q", u.Hostname()),
				fmt.Sprintf("socks connect tcp 192.0.2.1:1080->%s:80: unknown error", u.Hostname()),
			}
			if port := u.Port(); port != "" {
				causes = append(causes,
					fmt.Sprintf("dial tcp: address %s: invalid port", port),
					fmt.Sprintf("dial tcp 192.0.2.10:%s: connect: connection refused", port),
				)
			}
			for _, cause := range causes {
				urlErr := &url.Error{Op: "Post", URL: v.url, Err: errors.New(cause)}
				requestErr := urlErr.Error()
				jsonBody, err := json.Marshal(map[string]string{"error": requestErr})
				if err != nil {
					t.Fatal(err)
				}
				forms := map[string]string{
					"a request error":     RedactCredentials(requestErr),
					"a logged error":      RedactSecrets(requestErr),
					"a returned error":    RedactURLError(urlErr).Error(),
					"a logged send error": RedactRequestError(urlErr),
					"an echoed JSON body": RedactForCaller(string(jsonBody)),
				}
				for where, got := range forms {
					assertNoUserinfo(t, where, got, v.fragments)
					if !queryBeforeLastAt(v.url) && !strings.Contains(got, userinfoHost) {
						t.Errorf("%s lost the host: %s", where, got)
					}
				}

				w := httptest.NewRecorder()
				WriteError(w, ErrUpstreamProvider(0, "provider request failed: "+requestErr))
				assertNoUserinfo(t, "the 502 body", w.Body.String(), v.fragments)
			}
		})
	}
	if checked == 0 {
		t.Fatal("no URL in the set parses")
	}
}

// What a URL parse error quotes on its own, apart from the URL, is not shown,
// while the reason is kept.
func TestRedactCredentials_ParseErrorValue(t *testing.T) {
	_, portErr := http.NewRequest(http.MethodGet, "http://vecuser:"+userinfoFirst+"/rest@"+userinfoHost+"/v1", nil)
	if portErr == nil {
		t.Fatal("a password holding a slash parsed")
	}
	if got := RedactCredentials(portErr.Error()); strings.Contains(got, userinfoFirst) || !strings.Contains(got, "invalid port (value not shown) after host") {
		t.Errorf("RedactCredentials = %q", strings.ReplaceAll(got, userinfoFirst, "<userinfo>"))
	}

	_, escapeErr := http.NewRequest(http.MethodGet, "http://vecuser:pa%zz"+userinfoFirst+"@"+userinfoHost+"/v1", nil)
	if escapeErr == nil {
		t.Fatal("a password holding an invalid escape parsed")
	}
	if got := RedactCredentials(escapeErr.Error()); strings.Contains(got, "%zz") || strings.Contains(got, userinfoFirst) || !strings.Contains(got, "invalid URL escape (value not shown)") {
		t.Errorf("RedactCredentials = %q", strings.ReplaceAll(got, userinfoFirst, "<userinfo>"))
	}
}

// A logged request error shows none of a URL that does not parse, and is
// RedactSecrets otherwise.
func TestRedactRequestError(t *testing.T) {
	_, parseErr := http.NewRequest(http.MethodGet, "http://vecuser:"+userinfoFirst+" "+userinfoSecond+"@"+userinfoHost+"/v1", nil)
	if parseErr == nil {
		t.Fatal("a password holding a space parsed")
	}
	if got := RedactRequestError(parseErr); got != requestURLNotParsed {
		t.Errorf("RedactRequestError = %q, want %q", strings.NewReplacer(userinfoFirst, "<userinfo>", userinfoSecond, "<userinfo>").Replace(got), requestURLNotParsed)
	}

	sendErr := &url.Error{Op: "Get", URL: "http://vecuser:" + userinfoFirst + "@" + userinfoHost + "/v1", Err: errors.New("connection refused")}
	got := RedactRequestError(sendErr)
	if strings.Contains(got, userinfoFirst) || !strings.Contains(got, userinfoHost) || !strings.Contains(got, "connection refused") {
		t.Errorf("RedactRequestError = %q", strings.ReplaceAll(got, userinfoFirst, "<userinfo>"))
	}
}

// A URL that does not parse and holds no '@' has no clean split between a
// userinfo and a host, so its whole authority goes.
func TestRedactCredentials_UnparseableAuthorityWithoutAt(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"http://vecuser:" + userinfoFirst, "http://REDACTED"},
		{"failed: http://vecuser:" + userinfoFirst + "/x?q=1", "failed: http://REDACTED/x?REDACTED"},
	} {
		if got := RedactCredentials(tc.in); got != tc.want {
			t.Errorf("RedactCredentials = %q, want %q", strings.ReplaceAll(got, userinfoFirst, "<userinfo>"), tc.want)
		}
	}
}

// Following a userinfo past where a URL was cut, and removing what url.Parse
// took for a host from the rest of the message, stays linear in the length of
// the message, however many URLs it holds.
func TestRedactCredentials_ManyCutURLsStayLinear(t *testing.T) {
	var distinctHosts strings.Builder
	for i := range 50000 {
		fmt.Fprintf(&distinctHosts, "https://h%d?q@y lookup h%d ", i, i)
	}
	for name, hostile := range map[string]string{
		"unquoted":       strings.Repeat("https://h ", 50000) + "x@y",
		"quoted":         strings.Repeat(`"https://h `, 50000) + "x@y",
		"escaped":        strings.Repeat(`\"https://h `, 50000) + "x@y",
		"distinct hosts": distinctHosts.String(),
	} {
		start := time.Now()
		RedactCredentials(hostile)
		if elapsed := time.Since(start); elapsed > 2*time.Second {
			t.Errorf("%s: took %s for a %d byte message, want well under 2s", name, elapsed, len(hostile))
		}
	}
}

// A registered credential longer than the least margin widens how far
// ReadForCaller reads past what it keeps, so one that starts just before the
// cut is still read whole and removed, and what is kept after trimming the
// margin is the start of the body, not nothing.
func TestReadForCallerMarginCoversALongCredential(t *testing.T) {
	secret := "upstream-long-margin-credential-" + strings.Repeat("Lm4", 1700)
	AddConfigSecrets(secret)
	margin := readMargin()
	if len(secret) <= minReadMargin || margin < len(secret) {
		t.Fatalf("margin = %d for a %d byte credential, want at least its length", margin, len(secret))
	}

	keep := margin + 1000
	// The credential starts 10 bytes before the cut and ends inside what is read.
	body := strings.Repeat("a", keep-10) + secret + strings.Repeat("b", margin)
	got := ReadForCaller(strings.NewReader(body), keep)
	if got == "" {
		t.Fatal("nothing was kept")
	}
	if len(got) > keep {
		t.Errorf("kept %d bytes, want at most %d", len(got), keep)
	}
	for n := 8; n <= len(secret); n++ {
		if strings.Contains(got, secret[:n]) {
			t.Fatalf("the first %d characters of the credential were kept", n)
		}
	}
	if strings.Trim(got, "a") != "" {
		t.Errorf("kept more than the start of the body: %q", strings.Trim(got, "a"))
	}
}

// A credential spelled with \uXXXX escapes is longer than its plain form, and
// the read margin covers that spelling too: one that starts just before the cut
// is read whole and removed, not kept as a prefix.
func TestReadForCallerMarginCoversAnEscapedSpelling(t *testing.T) {
	secret := "margin-key" + strings.Repeat("+", 1500)
	AddConfigSecrets(secret)
	spelled := unicodeEscaped(secret, "%04x")
	margin := readMargin()
	if len(secret) >= minReadMargin || margin < len(spelled) {
		t.Fatalf("margin = %d for a %d byte spelling, want at least its length", margin, len(spelled))
	}

	keep := margin + 1000
	body := strings.Repeat("a", keep-10) + spelled + strings.Repeat("b", margin)
	got := ReadForCaller(strings.NewReader(body), keep)
	if strings.Contains(got, spelled[:8]) || strings.Contains(got, spelled[:len(spelled)/2]) {
		t.Errorf("part of the escaped credential was kept: %d bytes", len(got))
	}
	if strings.Trim(got, "a") != "" {
		t.Errorf("kept more than the start of the body: %q", strings.Trim(got, "a"))
	}
}
