package anthropic

// An upstream error body the adapter cannot parse becomes the error message,
// cut to 500 bytes. The cut must not keep part of a credential: when it
// lands inside a URL's userinfo (before the "@") or inside a query value,
// what is left must not carry the leading bytes of the secret. Status, type,
// code and the upstream statuses are as before, the text around the
// credential is kept, and a body with no credential in it is cut exactly as
// before.

import (
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const f2tLimit = 500

// f2tCreds are synthetic credential URLs, each with the secret it carries.
var f2tCreds = []struct{ name, url, secret string }{
	{"userinfo password", "https://svc:SYNTHPASSWORDLONGVALUE@provider.invalid/v1", "SYNTHPASSWORDLONGVALUE"},
	{"userinfo token only", "https://SYNTHUSERONLYTOKENVALUE@provider.invalid/v1", "SYNTHUSERONLYTOKENVALUE"},
	{"userinfo bad escape", "https://svc:SYNTH%zzBADESCAPEVALUE@provider.invalid/v1", "SYNTH%zzBADESCAPEVALUE"},
	{"query key", "https://provider.invalid/v1/models?key=SYNTHQUERYKEYVALUE&alt=sse", "SYNTHQUERYKEYVALUE"},
	{"query sig", "https://provider.invalid/blob?sv=2024&sig=SYNTHSIGNATUREVALUE&se=1", "SYNTHSIGNATUREVALUE"},
	{"query api_key", "https://provider.invalid/v1?api_key=SYNTHAPIKEYVALUE01", "SYNTHAPIKEYVALUE01"},
	{"query access_token", "https://provider.invalid/v1?access_token=SYNTHACCESSTOKENVALUE", "SYNTHACCESSTOKENVALUE"},
}

// f2tSite is one fallback that turns a raw upstream body into a message.
type f2tSite struct {
	lead, tail string // the body is lead + filler + " " + url + tail
	call       func(body string) *models.APIError
	want       func(msg string) string // the message made from the cut text
}

// f2tBody is a body whose 500-byte cut keeps exactly url[:keep].
func f2tBody(s f2tSite, url string, keep int) string {
	filler := f2tLimit - len(s.lead) - 1 - keep
	return s.lead + strings.Repeat("x", filler) + " " + url + s.tail
}

// f2tFields is e without its message.
func f2tFields(e *models.APIError) models.APIError {
	c := *e
	c.Message = ""
	return c
}

func f2tRun(t *testing.T, s f2tSite) {
	t.Helper()
	for _, cred := range f2tCreds {
		t.Run(cred.name, func(t *testing.T) {
			leaks := 0
			for keep := 0; keep <= len(cred.url); keep++ {
				body := f2tBody(s, cred.url, keep)
				got := s.call(body)
				if got == nil {
					t.Fatalf("keep %d: no error for %q", keep, body)
				}
				// The same body with the secret replaced by bytes of the same
				// length is the control: every field but the message matches.
				plain := strings.Replace(body, cred.secret, strings.Repeat("z", len(cred.secret)), 1)
				control := s.call(plain)
				if control == nil {
					t.Fatalf("keep %d: no error for %q", keep, plain)
				}
				if !reflect.DeepEqual(f2tFields(got), f2tFields(control)) {
					t.Errorf("keep %d: fields %+v, want %+v", keep, f2tFields(got), f2tFields(control))
				}
				if before := s.want(body[:f2tLimit-1-keep]); !strings.HasPrefix(got.Message, before) {
					t.Errorf("keep %d: message %q lost the text before the URL", keep, got.Message)
				}
				// Either cut and marked as cut, or (once the credential is
				// redacted the body may fit) whole, ending as the body ends.
				if !strings.HasSuffix(got.Message, "...") && !strings.HasSuffix(got.Message, s.tail) {
					t.Errorf("keep %d: message %q is neither marked as cut nor whole", keep, got.Message)
				}
				if strings.Contains(got.Message, cred.secret[:6]) {
					leaks++
					if leaks <= 3 {
						t.Errorf("keep %d: message keeps part of the secret: %q", keep, got.Message[f2tLimit-keep-8:])
					}
				}
			}
			if leaks > 3 {
				t.Errorf("%d more cuts keep part of the secret", leaks-3)
			}
		})
	}

	// Controls: a body with no credential is cut exactly as before, with or
	// without a URL straddling the cut; a short credential body is redacted
	// as before; a body of exactly the limit is not cut.
	for keep := 0; keep <= 40; keep += 8 {
		body := f2tBody(s, "https://provider.invalid/v1/chat/completions?alt=sse", keep)
		if got, want := s.call(body).Message, s.want(body[:f2tLimit]+"..."); got != want {
			t.Errorf("no credential, keep %d: message %q, want %q", keep, got, want)
		}
	}
	short := s.lead + "proxy failed https://svc:SYNTHPASSWORDLONGVALUE@provider.invalid/v1" + s.tail
	if got, want := s.call(short).Message, s.want(models.RedactCredentials(short)); got != want {
		t.Errorf("short body: message %q, want %q", got, want)
	}
	url := "https://provider.invalid/v1"
	exact := s.lead + strings.Repeat("x", f2tLimit-len(s.lead)-1-len(url)-len(s.tail)) + " " + url + s.tail
	if got, want := s.call(exact).Message, s.want(exact); got != want {
		t.Errorf("body of exactly the limit: message %q, want %q", got, want)
	}
}

const f2tHTMLLead = "<html><body>proxy error: "
const f2tHTMLTail = " failed</body></html>"

func TestFinal2TruncateAnthropicRawBodyFallback(t *testing.T) {
	f2tRun(t, f2tSite{lead: f2tHTMLLead, tail: f2tHTMLTail,
		call: func(b string) *models.APIError { return parseAnthropicError(400, []byte(b)) },
		want: func(m string) string { return "anthropic error (HTTP 400): " + m }})
}

func TestFinal2TruncateAnthropicStreamErrorFallback(t *testing.T) {
	f2tRun(t, f2tSite{lead: "event: error proxy says: ", tail: " failed",
		call: func(b string) *models.APIError { return parseStreamError([]byte(b)) },
		want: func(m string) string { return "anthropic: stream failed: " + m }})
}
