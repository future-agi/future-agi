package models

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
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
	chain := strings.Repeat("a->", 400000) + "a"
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

// assertSameText fails when got is not want, quoting both from a little
// before the first byte where they differ.
func assertSameText(t *testing.T, got, want string) {
	t.Helper()
	if got == want {
		return
	}
	i := 0
	for i < len(got) && i < len(want) && got[i] == want[i] {
		i++
	}
	from := max(0, i-20)
	t.Errorf("got %d bytes, want %d, first differing at byte %d: got %.60q, want %.60q", len(got), len(want), i, got[from:], want[from:])
}

// shortestOfThree is the shortest time f takes in three calls, which keeps
// one slow call on a busy runner from deciding a comparison.
func shortestOfThree(f func()) time.Duration {
	shortest := time.Duration(-1)
	for range 3 {
		start := time.Now()
		f()
		if elapsed := time.Since(start); shortest < 0 || elapsed < shortest {
			shortest = elapsed
		}
	}
	return shortest
}

// A word of thousands of "->", among thousands of pieces of distinct lengths
// that end in '-', is read once: no rest of the word is looked up once per
// segment of it. The same message with a single such piece is the baseline,
// so the bound holds with the race detector on or a slow runner, while work
// that grows with the number of piece lengths (about 8e9 bytes read again
// here) fails it.
func TestRemoveMisreadUserinfo_ManyArrowPieceLengths(t *testing.T) {
	const words = 400
	many := map[string]bool{"misreadhost": true}
	for n := 4; n <= 9001; n += 3 {
		many[strings.Repeat("b", n-1)+"-"] = true
	}
	one := map[string]bool{"misreadhost": true, "bbb-": true}
	word := strings.Repeat("a->", 3000) + "a "
	msg := strings.Repeat(word, words) + "misreadhost"
	want := strings.Repeat(word, words) + redacted
	var got string
	withMany := shortestOfThree(func() { got = removeMisreadUserinfo(msg, many) })
	assertSameText(t, got, want)
	withOne := shortestOfThree(func() { got = removeMisreadUserinfo(msg, one) })
	assertSameText(t, got, want)
	if withMany > 3*withOne+50*time.Millisecond {
		t.Fatalf("%d words of 3000 \"->\" took %s among %d pieces, %s with one", words, withMany, len(many), withOne)
	}
}

// Hosts in markup found one after another before one far "->" are each
// replaced, and finding each does not read on to that arrow again.
func TestRemoveMisreadUserinfo_MarkupHostsBeforeFarArrow(t *testing.T) {
	const hosts = 200000
	pieces := map[string]bool{"yy-": true}
	msg := "lookup " + strings.Repeat("<yy-", hosts) + "->z"
	start := time.Now()
	got := removeMisreadUserinfo(msg, pieces)
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("%d hosts in markup before one \"->\" took %s", hosts, elapsed)
	}
	assertSameText(t, got, "lookup "+strings.Repeat("<"+redacted, hosts)+"->z")
}

// A run of misreadWrapping that holds one host in markup after another, ahead
// of one far "->", is read once, not once per host.
func TestRemoveMisreadUserinfo_WrappingRunAcrossMarkupHosts(t *testing.T) {
	const hosts = 200000
	pieces := map[string]bool{"(": true, "a->b": true}
	msg := "lookup " + strings.Repeat("<(", hosts) + "->z"
	start := time.Now()
	got := removeMisreadUserinfo(msg, pieces)
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("%d hosts in one run of wrapping took %s", hosts, elapsed)
	}
	assertSameText(t, got, "lookup "+strings.Repeat("<"+redacted, hosts)+"->z")
}

// A word whose tail is shared, thousands of bytes deep, by the tails of a
// thousand pieces that never match it is walked back once, not once per
// segment of it. The count of words keeps the call well under its bound with
// the race detector on.
func TestRemoveMisreadUserinfo_DeepSharedTail(t *testing.T) {
	const words = 100
	word := strings.Repeat("a->", 3000) + "a"
	pieces := map[string]bool{"misreadhost": true}
	for n := 4; n <= 3001; n += 3 {
		pieces["c"+word[len(word)-n+1:]] = true
	}
	msg := strings.Repeat(word+" ", words) + "misreadhost"
	start := time.Now()
	got := removeMisreadUserinfo(msg, pieces)
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("%d words sharing a deep tail with %d pieces took %s", words, len(pieces), elapsed)
	}
	assertSameText(t, got, strings.Repeat(word+" ", words)+redacted)
}

// A "->" whose '>' is the JSON escape encoding/json writes is read as the
// arrow, and the escape is written back where nothing is replaced.
func TestRemoveMisreadUserinfo_JSONEscapedArrow(t *testing.T) {
	enc, err := json.Marshal(">")
	if err != nil {
		t.Fatal(err)
	}
	if string(enc) != `"`+jsonGT+`"` {
		t.Fatalf("jsonGT is %q, encoding/json writes %s", jsonGT, enc)
	}
	pieces := map[string]bool{"pass->word": true, "misreadhost": true}
	for _, c := range [][2]string{
		{"said pass-" + jsonGT + "word.", "said " + redacted + "."},
		{"proxy 192.0.2.1:1080-" + jsonGT + "misreadhost", "proxy 192.0.2.1:1080-" + jsonGT + redacted},
		{"other a-" + jsonGT + "b", "other a-" + jsonGT + "b"},
	} {
		if got := removeMisreadUserinfo(c[0], pieces); got != c[1] {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want %q", c[0], got, c[1])
		}
	}
}

// The '>' of a "->" spelled as a named entity in any letter case or with no
// closing ';', as a numeric entity in decimal or hex with leading zeros, or as
// a JSON escape with an upper case digit, is read as the arrow, and an arrow
// left alone keeps its spelling. A number of more than eight digits, or of
// another value, is not read as '>'.
func TestRemoveMisreadUserinfo_ArrowSpellings(t *testing.T) {
	pieces := map[string]bool{"pass->word": true, "misreadhost": true}
	upperJSON := jsonGT[:len(jsonGT)-1] + "E"
	for _, spelling := range []string{"&GT;", "&#62;", "&#062;", "&#00000062;", "&#x3e;", "&#X3E;", "&gt", upperJSON} {
		msg := "said pass-" + spelling + "word. other a-" + spelling + "b"
		want := "said " + redacted + ". other a-" + spelling + "b"
		if got := removeMisreadUserinfo(msg, pieces); got != want {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want %q", msg, got, want)
		}
	}
	for _, spelling := range []string{"&#000000062;", "&#621;", "&#x3f;"} {
		msg := "said pass-" + spelling + "word."
		if got := removeMisreadUserinfo(msg, pieces); got != msg {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want it unchanged", msg, got)
		}
	}
}

// A piece that holds a "->" spelled as an entity is read the same way as the
// message, so it is still found.
func TestRemoveMisreadUserinfo_PieceWithSpelledArrow(t *testing.T) {
	pieces := map[string]bool{"pass-&gt;word": true, "misreadhost": true}
	if got, want := removeMisreadUserinfo("said pass-&gt;word.", pieces), "said "+redacted+"."; got != want {
		t.Errorf("got %q, want %q", got, want)
	}
}

// A host in markup that ends before the arrow is not taken on its own: the
// segment it sits in is tried whole first, so a piece that holds markup is
// replaced entirely instead of showing its outer part around a shorter piece.
func TestRemoveMisreadUserinfo_MarkupHostBeforeArrowLeftToSegment(t *testing.T) {
	pieces := map[string]bool{"w<b>": true, "b": true, "q->r": true}
	for _, c := range [][2]string{
		{"x w<b>->z", "x " + redacted + "->z"},
		{"x a<b>->z", "x a<" + redacted + ">->z"},
	} {
		if got := removeMisreadUserinfo(c[0], pieces); got != c[1] {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want %q", c[0], got, c[1])
		}
	}
}

// When a core that ends in '-' is replaced, the '>' after it is written back
// as it was spelled, in a word and in markup.
func TestRemoveMisreadUserinfo_SpellingKeptAfterCore(t *testing.T) {
	pieces := map[string]bool{"pass-": true}
	for _, c := range [][2]string{
		{"said pass-&gt; ok", "said " + redacted + "&gt; ok"},
		{"said <b>pass-&gt;</b>", "said <b>" + redacted + "&gt;</b>"},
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
	if got := RedactCredentials(portErr.Error()); strings.Contains(got, userinfoFirst) || (!strings.Contains(got, "invalid port (value not shown) after host") && !strings.Contains(got, `invalid port ":REDACTED" after host`)) {
		t.Errorf("RedactCredentials = %q", strings.ReplaceAll(got, userinfoFirst, "<userinfo>"))
	}

	_, escapeErr := http.NewRequest(http.MethodGet, "http://vecuser:pa%zz"+userinfoFirst+"@"+userinfoHost+"/v1", nil)
	if escapeErr == nil {
		t.Fatal("a password holding an invalid escape parsed")
	}
	if got := RedactCredentials(escapeErr.Error()); strings.Contains(got, userinfoFirst) || !strings.Contains(got, "invalid URL escape") {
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
		{"http://vecuser:" + userinfoFirst, "http://vecuser:REDACTED"},
		{"failed: http://vecuser:" + userinfoFirst + "/x?q=1", "failed: http://vecuser:REDACTED/x?REDACTED"},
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

// A worst-case shared-tail walk across many pieces stays bounded in time and
// allocations because suffixHits steps in constant time when all remaining
// pieces share the byte at depth d.
func TestRemoveMisreadUserinfo_SharedTailWalkAllocsBounded(t *testing.T) {
	tail := strings.Repeat("a->", 500) + "a"
	reversed := make([]string, 0, 2048)
	for i := range 2048 {
		reversed = append(reversed, reversedBytes(fmt.Sprintf("p%04d%s", i, tail)))
	}
	slices.Sort(reversed)
	r := &misreadRedactor{
		message:  "x" + tail,
		reversed: reversed,
	}
	// Warm slice capacity once before measuring allocations.
	r.wordHits = r.suffixHits(r.wordHits, 0, len(r.message))
	allocs := testing.AllocsPerRun(20, func() {
		r.wordHits = r.suffixHits(r.wordHits, 0, len(r.message))
	})
	if allocs > 0 {
		t.Fatalf("suffixHits allocated %.1f times per shared-tail walk, want 0", allocs)
	}
	if len(r.wordHits) != 0 {
		t.Fatalf("unexpected suffix hits: %v", r.wordHits)
	}
}

// Two different spellings of '>' in the same message are each preserved where
// nothing is replaced and matched where a piece is present.
func TestRemoveMisreadUserinfo_MultipleArrowSpellingsInOneMessage(t *testing.T) {
	pieces := map[string]bool{"pass->word": true}
	msg := `a-&gt;b c-&#62;d pass-` + jsonGT + `word e-&#x3e;f`
	want := `a-&gt;b c-&#62;d ` + redacted + ` e-&#x3e;f`
	if got := removeMisreadUserinfo(msg, pieces); got != want {
		t.Errorf("got %q, want %q", got, want)
	}
}

// Numeric entities without a trailing semicolon are recognized as '>' spellings
// and preserved verbatim when not replaced.
func TestRemoveMisreadUserinfo_NumericEntitiesWithoutSemicolon(t *testing.T) {
	pieces := map[string]bool{"pass->word": true}
	for _, c := range [][2]string{
		{"said pass-&#62word.", "said " + redacted + "."},
		{"said pass-&#0062word.", "said " + redacted + "."},
		{"said pass-&#x3eword.", "said " + redacted + "."},
		{"said pass-&#X003Eword.", "said " + redacted + "."},
		{"keep a-&#62b and c-&#x3ed", "keep a-&#62b and c-&#x3ed"},
	} {
		if got := removeMisreadUserinfo(c[0], pieces); got != c[1] {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want %q", c[0], got, c[1])
		}
	}
}

// A word whose core is shorter than the word (because of trailing wrapping)
// still finds the core on a deep shared-tail walk and preserves the wrapping.
func TestRemoveMisreadUserinfo_CoreShorterThanWordOnDeepWalk(t *testing.T) {
	core := "p->" + strings.Repeat("a->", 200) + "a"
	pieces := map[string]bool{core: true}
	for i := range 256 {
		pieces[fmt.Sprintf("q%03d%s", i, core[1:])] = true
	}
	msg := "seen (" + core + "))) done"
	want := "seen (" + redacted + "))) done"
	if got := removeMisreadUserinfo(msg, pieces); got != want {
		t.Errorf("core not replaced on deep walk: got %d bytes, want %d", len(got), len(want))
	}
}

// A piece ending in '-' followed by '>' (plain or spelled) and more text is
// replaced consistently across all spellings while preserving the '>'.
func TestRemoveMisreadUserinfo_PieceEndingInDashBeforeArrow(t *testing.T) {
	pieces := map[string]bool{"pass-": true}
	for _, c := range [][2]string{
		{"said pass->word", "said " + redacted + ">word"},
		{"said pass-&gt;word", "said " + redacted + "&gt;word"},
		{"said pass-" + jsonGT + "word", "said " + redacted + jsonGT + "word"},
		{"said pass-&#62;word", "said " + redacted + "&#62;word"},
		{"said (pass-&gt;word)", "said (" + redacted + "&gt;word)"},
	} {
		if got := removeMisreadUserinfo(c[0], pieces); got != c[1] {
			t.Errorf("removeMisreadUserinfo(%q) = %q, want %q", c[0], got, c[1])
		}
	}
}

// Reading pieces' arrow spellings does not depend on whether the message has
// any spelled arrows, so both directions agree.
func TestRemoveMisreadUserinfo_PieceSpelledArrowMatchesPlainMessage(t *testing.T) {
	pieces := map[string]bool{"pass-&gt;word": true}
	if got, want := removeMisreadUserinfo("said pass->word.", pieces), "said "+redacted+"."; got != want {
		t.Errorf("got %q, want %q", got, want)
	}
}

// End to end through RedactCredentials and RedactForCaller with an ambiguous
// URL whose misread host contains "->": the misread userinfo is redacted while
// the real host is preserved.
func TestRedactCredentialsAndCaller_URLHostWithArrow(t *testing.T) {
	misreadHost := "secret->piece"
	raw := "dial tcp: lookup " + misreadHost + ": parse \"https://" + misreadHost + "/path@" + userinfoHost + "/v1\": no such host"
	for _, tc := range []struct {
		name string
		got  string
	}{
		{"RedactCredentials", RedactCredentials(raw)},
		{"RedactForCaller", RedactForCaller(raw)},
	} {
		if strings.Contains(tc.got, misreadHost) || strings.Contains(tc.got, "secret") {
			t.Errorf("%s leaked misread arrow host: %q", tc.name, tc.got)
		}
		if !strings.Contains(tc.got, userinfoHost) {
			t.Errorf("%s dropped real host %q: %q", tc.name, userinfoHost, tc.got)
		}
	}
}

// Spelling patterns handle trailing backslashes without leaving one behind,
// accept valid U+FFFD runes, reuse cached regexes across per-request secrets,
// and prefilter secrets with no literal prefix on their longest alnum run.
func TestSpellingPattern_BackslashSuffixAndReplacementCharAndCacheAndPrefilter(t *testing.T) {
	// Trailing backslash in a JSON-escaped message must not leave a stray '\'.
	bsSecret := `sec-value-1234\`
	bsMsg := `{"err":"sec-value-1234\\"}`
	if got := RedactSecrets(bsMsg, bsSecret); got != `{"err":"`+redacted+`"}` {
		t.Errorf("trailing backslash left behind: got %q", got)
	}

	// Secret holding valid U+FFFD still gets a spelling pattern.
	fffdSecret := "tok-\ufffd-value-99"
	if re := spellingPattern(fffdSecret); re == nil {
		t.Fatalf("spellingPattern returned nil for valid U+FFFD secret")
	}
	fffdMsg := `{"err":"tok-\ufffd-value-99"}`
	if got := RedactSecrets(fffdMsg, fffdSecret); got != `{"err":"`+redacted+`"}` {
		t.Errorf("U+FFFD secret not redacted: got %q", got)
	}
	if re := spellingPattern("bad-\xff-utf8"); re != nil {
		t.Errorf("spellingPattern should return nil for invalid UTF-8")
	}

	// Per-request secrets reuse the cached compiled spelling pattern.
	cacheSecret := "cache-check+secret/value"
	n1 := newNamedSecret(cacheSecret)
	n2 := newNamedSecret(cacheSecret)
	if n1.mixed.pattern() == nil || n1.mixed.pattern() != n2.mixed.pattern() {
		t.Errorf("expected cached *regexp.Regexp reuse across per-request namedSecret values")
	}

	// Secret with no literal prefix (PEM header) prefilters on longest alnum run.
	pemSecret := "-----BEGIN PRIVATE KEY-----"
	pemNamed := newNamedSecret(pemSecret)
	if pemNamed.mixed.prefilter != "PRIVATE" {
		t.Errorf("prefilter = %q, want %q", pemNamed.mixed.prefilter, "PRIVATE")
	}
	pemMsg := `{"err":"\u002d----BEGIN PRIVATE KEY----\u002d"}`
	if got := RedactSecrets(pemMsg, pemSecret); got != `{"err":"`+redacted+`"}` {
		t.Errorf("mixed-escape PEM header not redacted: got %q", got)
	}
}
