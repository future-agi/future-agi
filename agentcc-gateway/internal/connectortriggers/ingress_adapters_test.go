package connectortriggers

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestTriggerNamedHeaderIdentity(t *testing.T) {
	for _, names := range [][2]string{{"Linear-Delivery", "Linear-Event"}, {"Request-ID", "Sentry-Hook-Resource"}} {
		t.Run(names[0], func(t *testing.T) {
			v, key := rawVendor(), triggerKey(t)
			v.IdentitySource, v.EventIDHeader, v.EventTypeHeader = "headers", names[0], names[1]
			body := []byte(`{"id":"untrusted-body-id","type":"not-the-header-event","n":9007199254740993}`)
			request := func() *http.Request {
				r := vendorRequest(body, v, v.Prefix+vendorMAC(key, body))
				r.Header.Set(strings.ToLower(names[0]), "delivery-1")
				r.Header.Set(strings.ToLower(names[1]), v.Event)
				return r
			}
			now := time.Unix(1_800_000_000, 0)
			a, err := readFixtureEvent(httptest.NewRecorder(), request(), v, key, "connector-a", now)
			if err != nil || a.ID != "delivery-1" || !a.DigestReplay || !bytes.Contains(a.Envelope, body) {
				t.Fatalf("header identity must preserve raw data and require digest replay: %+v %v", a, err)
			}
			r := request()
			r.Header.Set(names[0], "delivery-2")
			b, err := readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
			if err != nil || b.ID == a.ID || !b.DigestReplay || b.Digest != a.Digest {
				t.Fatalf("changed unsigned delivery header must retain replay digest: %+v %v", b, err)
			}
			for _, change := range []func(*http.Request){
				func(r *http.Request) { r.Header.Del(names[0]) },
				func(r *http.Request) { r.Header.Del(names[1]) },
				func(r *http.Request) { r.Header.Add(names[0], "delivery-1") },
				func(r *http.Request) { r.Header.Add(names[1], v.Event) },
				func(r *http.Request) { r.Header.Set(names[0], " ") },
				func(r *http.Request) { r.Header.Set(names[1], "other") },
			} {
				r := request()
				change(r)
				_, err := readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
				requireTriggerStatus(t, err, http.StatusBadRequest)
			}
			r = request()
			r.Header.Set(v.Header, v.Prefix+vendorMAC(key, append(body, ' ')))
			_, err = readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
			requireTriggerStatus(t, err, http.StatusUnauthorized)
		})
	}
}

func TestTriggerSlackV0(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	v.Format, v.Header, v.Prefix = "slack-v0", "X-Slack-Signature", "v0="
	v.Event, v.EventIDPointer, v.EventTypePointer = "app_mention", "/event_id", "/event/type"
	body := []byte(`{"event_id":"Ev1","type":"event_callback","event":{"type":"app_mention"}}`)
	now := time.Unix(1_800_000_000, 0)
	request := func(timestamp string) *http.Request {
		signature := "v0=" + vendorMAC(key, append([]byte("v0:"+timestamp+":"), body...))
		r := vendorRequest(body, v, signature)
		r.Header.Set("X-Slack-Request-Timestamp", timestamp)
		return r
	}
	for _, offset := range []int64{-301, -300, 0, 300, 301} {
		r := request(strconv.FormatInt(now.Unix()+offset, 10))
		event, err := readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
		if offset < -300 || offset > 300 {
			requireTriggerStatus(t, err, http.StatusUnauthorized)
		} else if err != nil || event.ID != "Ev1" || event.DigestReplay {
			t.Fatalf("Slack offset %d: %+v %v", offset, event, err)
		}
	}
	for _, timestamp := range []string{"", "01800000000", "+1800000000", "-1", "1.8e9", "9223372036854775807", "-9223372036854775808", "1800000000,1800000000"} {
		_, err := readFixtureEvent(httptest.NewRecorder(), request(timestamp), v, key, "connector-a", now)
		requireTriggerStatus(t, err, http.StatusUnauthorized)
	}
	ts := strconv.FormatInt(now.Unix(), 10)
	for _, change := range []func(*http.Request){
		func(r *http.Request) { r.Header.Del("X-Slack-Request-Timestamp") },
		func(r *http.Request) { r.Header.Add("X-Slack-Request-Timestamp", ts) },
		func(r *http.Request) { r.Header.Set("X-Slack-Request-Timestamp", strconv.FormatInt(now.Unix()+1, 10)) },
		func(r *http.Request) { r.Header.Add(v.Header, r.Header.Get(v.Header)) },
		func(r *http.Request) {
			r.Header.Set(v.Header, strings.Replace(r.Header.Get(v.Header), "v0=", "v1=", 1))
		},
		func(r *http.Request) {
			digest, _ := hex.DecodeString(strings.TrimPrefix(r.Header.Get(v.Header), "v0="))
			r.Header.Set(v.Header, "v0="+base64.StdEncoding.EncodeToString(digest))
		},
		func(r *http.Request) { r.Body = http.NoBody },
	} {
		r := request(ts)
		change(r)
		_, err := readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
		requireTriggerStatus(t, err, http.StatusUnauthorized)
	}
	r := request(ts)
	r.Body = clockedFixtureBody{Reader: bytes.NewReader(body), after: func() { now = now.Add(301 * time.Second) }}
	_, err := ReadVerifiedEvent(httptest.NewRecorder(), r, v, key, "connector-a", func() time.Time { return now })
	requireTriggerStatus(t, err, http.StatusUnauthorized)
}

// https://shopify.dev/docs/apps/build/webhooks/subscribe/https (fetchedAt 2026-11-16):
// "Each HTTPS delivery includes a base64-encoded HMAC signature in the X-Shopify-Hmac-SHA256 header, generated using your app's client secret and the raw request body."
func TestTriggerRawHMACEncoding(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	v.Header, v.Prefix, v.Encoding = "X-Shopify-Hmac-SHA256", "", "base64"
	body := []byte(`{"id":"evt-1","type":"fixture.created"}`)
	digest, _ := hex.DecodeString(vendorMAC(key, body))
	good := base64.StdEncoding.EncodeToString(digest)
	now := time.Unix(1_800_000_000, 0)
	for _, encoding := range []string{"", "hex", "base64"} {
		v.Encoding = encoding
		signature := vendorMAC(key, body)
		if encoding == "base64" {
			signature = good
		}
		event, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, signature), v, key, "connector-a", now)
		if err != nil || event.ID != "evt-1" {
			t.Fatalf("%q: %+v %v", encoding, event, err)
		}
	}
	for _, signature := range []string{vendorMAC(key, body), strings.TrimSuffix(good, "="), good + "\n", " " + good, "sha256=" + good, base64.StdEncoding.EncodeToString(digest[:31]), strings.Repeat("!", 44)} {
		_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, signature), v, key, "connector-a", now)
		requireTriggerStatus(t, err, http.StatusUnauthorized)
	}
	_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(append(body, ' '), v, good), v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
	v.Encoding = "hex"
	_, err = readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, good), v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
}

func TestTriggerAdapterConfiguration(t *testing.T) {
	for _, change := range []func(*Vendor){
		func(v *Vendor) { v.Encoding = "base64url" },
		func(v *Vendor) { v.Format, v.Prefix, v.Encoding = "stripe-v1", "v1=", "base64" },
		func(v *Vendor) { v.Format, v.Prefix, v.Encoding = "slack-v0", "v0=", "base64" },
		func(v *Vendor) { v.Format = "slack-v0" },
		func(v *Vendor) { v.IdentitySource = "headers" },
		func(v *Vendor) { v.EventIDHeader = "X-ID" },
		func(v *Vendor) { v.EventTypeHeader = "X-Type" },
		func(v *Vendor) {
			v.IdentitySource, v.EventIDHeader, v.EventTypeHeader = "headers", "Bad Header", "X-Type"
		},
		func(v *Vendor) {
			v.IdentitySource, v.EventIDHeader, v.EventTypeHeader = "headers", "X-ID", "X-Type\r\n"
		},
		func(v *Vendor) {
			v.IdentitySource, v.EventIDHeader, v.EventTypeHeader = "headers", strings.Repeat("a", 65), "X-Type"
		},
		func(v *Vendor) {
			v.IdentitySource, v.EventIDHeader, v.EventTypeHeader, v.EventIDPointer = "headers", "X-ID", "X-Type", "/wrong"
		},
	} {
		v := rawVendor()
		change(&v)
		_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(nil, rawVendor(), ""), v, triggerKey(t), "connector-a", time.Now())
		requireTriggerStatus(t, err, http.StatusServiceUnavailable)
	}
}

// https://www.twilio.com/docs/usage/webhooks/webhooks-security (fetchedAt 2026-11-18):
// "Twilio sends the signature in the X-Twilio-Signature HTTP header." "To create this signature, Twilio combines, then hashes, the
// following data: The webhook URL set in Twilio; All request parameters. By default, Twilio hashes the data with HMAC-SHA1, using
// your account auth token as the secret key." "Twilio sorts these parameters alphabetically and appends them to the URL when
// calculating the signature." "For these requests, Twilio appends a bodySHA256 query parameter to your webhook URL. The parameter
// value is a SHA-256 hash of the raw JSON request body." "If you decode or re-encode the URL, signature validation fails."
// The page's two samples give the URL, parameters, JSON body and signatures but read the auth token from TWILIO_AUTH_TOKEN, so their
// signatures cannot be reproduced. The fixed vectors below keep the page's URLs, parameters, JSON body and bodySHA256 (which does
// match that body) and sign them with the fixture token "12345" by the page's algorithm, computed independently of this package.
const (
	twilioFixtureToken   = "12345"
	twilioDocFormURL     = "https://mycompany.com/myapp"
	twilioDocFormBody    = "CallSid=CA1234567890ABCDE&Caller=%2B12349013030&Digits=1234&From=%2B12349013030&To=%2B18005551212"
	twilioDocFormSig     = "3KI2uRuYyAdhZIJXcpU0izDUzWI="
	twilioDocJSONBodySHA = "5ccde7145dfb8f56479710896586cb9d5911809d83afbe34627818790db0aec9"
	twilioDocJSONURL     = "https://example.com/myapp?bodySHA256=" + twilioDocJSONBodySHA
	twilioDocJSONBody    = `{"CallSid":"CA1234567890ABCDE","Caller":"+12349013030"}`
	twilioDocJSONSig     = "hPXmLwIy3Fgqv1i9KPmH/HhQ6zo="
)

// The page's parameters carry no event type, so these fixtures read the type
// from a parameter the samples do send; the catalog declares real pointers.
func twilioVendor(publicURL, typePointer, event string) Vendor {
	return Vendor{Scheme: "hmac-sha256", Header: "X-Twilio-Signature", Prefix: "", Format: "twilio-sha1", Encoding: "base64",
		Event: event, EventIDPointer: "/CallSid", EventTypePointer: typePointer, PublicURL: publicURL}
}

func twilioMAC(key []byte, message string) string {
	h := hmac.New(sha1.New, key)
	_, _ = h.Write([]byte(message))
	return base64.StdEncoding.EncodeToString(h.Sum(nil))
}

func twilioRequest(target, contentType, body, signature string) *http.Request {
	r := httptest.NewRequest(http.MethodPost, target, strings.NewReader(body))
	if contentType != "" {
		r.Header.Set("Content-Type", contentType)
	}
	if signature != "" {
		r.Header.Set("X-Twilio-Signature", signature)
	}
	return r
}

func TestTriggerTwilioSHA1FormVector(t *testing.T) {
	key, now := []byte(twilioFixtureToken), time.Unix(1_800_000_000, 0)
	v := twilioVendor("https://mycompany.com", "/Digits", "1234")
	const form = "application/x-www-form-urlencoded"
	if got := twilioMAC(key, twilioDocFormURL+"CallSidCA1234567890ABCDECaller+12349013030Digits1234From+12349013030To+18005551212"); got != twilioDocFormSig {
		t.Fatalf("fixture vector drifted: %s", got)
	}
	for _, body := range []string{twilioDocFormBody, "To=%2B18005551212&From=%2B12349013030&Digits=1234&Caller=%2B12349013030&CallSid=CA1234567890ABCDE"} {
		for _, contentType := range []string{form, form + "; charset=utf-8"} {
			event, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest("/myapp", contentType, body, twilioDocFormSig), v, key, "connector-a", now)
			if err != nil || event.ID != "CA1234567890ABCDE" || !event.DigestReplay {
				t.Fatalf("documented form vector (%q, %q): %+v %v", body, contentType, event, err)
			}
			if !bytes.Contains(event.Envelope, []byte(`"data":{"CallSid":"CA1234567890ABCDE","Caller":"+12349013030","Digits":"1234","From":"+12349013030","To":"+18005551212"}`)) {
				t.Fatalf("form parameters must reach the envelope as a JSON object of strings: %s", event.Envelope)
			}
		}
	}
	// Name+value pairs are joined without separators, so the same signature
	// covers a body whose parameter boundaries moved. That must replay as the
	// same delivery: dedupe on the signed message, not on a reshapable ID.
	original, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest("/myapp", form, twilioDocFormBody, twilioDocFormSig), v, key, "connector-a", now)
	if err != nil {
		t.Fatal(err)
	}
	for _, body := range []string{
		"CallSid=CA1234567890ABCDECaller%2B12349013030&Digits=1234&From=%2B12349013030&To=%2B18005551212",
		"CallSid=CA1234567890ABC&DECaller=%2B12349013030&Digits=1234&From=%2B12349013030&To=%2B18005551212",
	} {
		resplit, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest("/myapp", form, body, twilioDocFormSig), v, key, "connector-a", now)
		if err == nil && (!resplit.DigestReplay || resplit.Digest != original.Digest) {
			t.Fatalf("re-split body %q must share the original's replay digest: %+v vs %+v", body, resplit, original)
		}
	}
	unsorted := twilioMAC(key, twilioDocFormURL+"To+18005551212From+12349013030Digits1234Caller+12349013030CallSidCA1234567890ABCDE")
	altered := strings.Replace(twilioDocFormBody, "Digits=1234", "Digits=1235", 1)
	digest, _ := base64.StdEncoding.DecodeString(twilioDocFormSig)
	for name, tc := range map[string]struct{ target, contentType, body, signature string }{
		"reordered params signed":  {"/myapp", form, twilioDocFormBody, unsorted},
		"altered value":            {"/myapp", form, altered, twilioDocFormSig},
		"added param":              {"/myapp", form, twilioDocFormBody + "&Extra=1", twilioDocFormSig},
		"dropped param":            {"/myapp", form, strings.TrimSuffix(twilioDocFormBody, "&To=%2B18005551212"), twilioDocFormSig},
		"repeated param":           {"/myapp", form, twilioDocFormBody + "&To=%2B18005551212", twilioDocFormSig},
		"wrong token":              {"/myapp", form, twilioDocFormBody, twilioMAC([]byte("54321"), twilioDocFormURL+"CallSidCA1234567890ABCDECaller+12349013030Digits1234From+12349013030To+18005551212")},
		"missing header":           {"/myapp", form, twilioDocFormBody, ""},
		"non-base64 header":        {"/myapp", form, twilioDocFormBody, strings.Repeat("!", 28)},
		"hex header":               {"/myapp", form, twilioDocFormBody, hex.EncodeToString(digest)},
		"unpadded header":          {"/myapp", form, twilioDocFormBody, strings.TrimSuffix(twilioDocFormSig, "=")},
		"padded whitespace header": {"/myapp", form, twilioDocFormBody, " " + twilioDocFormSig},
		"sha256 length header":     {"/myapp", form, twilioDocFormBody, base64.StdEncoding.EncodeToString(make([]byte, 32))},
		"different query":          {"/myapp?x=1", form, twilioDocFormBody, twilioDocFormSig},
		"empty query marker":       {"/myapp?", form, twilioDocFormBody, twilioDocFormSig},
		"different path":           {"/myapp/", form, twilioDocFormBody, twilioDocFormSig},
		"missing content type":     {"/myapp", "", twilioDocFormBody, twilioDocFormSig},
		"unsupported content type": {"/myapp", "text/plain", twilioDocFormBody, twilioDocFormSig},
		"malformed form":           {"/myapp", form, twilioDocFormBody + "&%zz=1", twilioDocFormSig},
	} {
		_, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest(tc.target, tc.contentType, tc.body, tc.signature), v, key, "connector-a", now)
		if err == nil {
			t.Fatalf("%s: accepted", name)
		}
		requireTriggerStatus(t, err, http.StatusUnauthorized)
	}
	r := twilioRequest("/myapp", form, twilioDocFormBody, twilioDocFormSig)
	r.Header.Add("X-Twilio-Signature", twilioDocFormSig)
	_, err = readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
	r = twilioRequest("/myapp", form, twilioDocFormBody, twilioDocFormSig)
	r.Header.Add("Content-Type", form)
	_, err = readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
	for _, base := range []string{"https://mycompany.com:443", "https://mycompany.com:8443", "http://mycompany.com", "https://www.mycompany.com"} {
		_, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest("/myapp", form, twilioDocFormBody, twilioDocFormSig), twilioVendor(base, "/Digits", "1234"), key, "connector-a", now)
		requireTriggerStatus(t, err, http.StatusUnauthorized)
	}
	// Invalid UTF-8 cannot become the JSON envelope without being rewritten.
	invalid := "CallSid=CA1&Digits=1234&Note=%FF"
	signature := twilioMAC(key, twilioDocFormURL+"CallSidCA1Digits1234Note\xff")
	_, err = readFixtureEvent(httptest.NewRecorder(), twilioRequest("/myapp", form, invalid, signature), v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusBadRequest)
}

func TestTriggerTwilioSHA1JSONVector(t *testing.T) {
	key, now := []byte(twilioFixtureToken), time.Unix(1_800_000_000, 0)
	v := twilioVendor("https://example.com", "/Caller", "+12349013030")
	sum := sha256.Sum256([]byte(twilioDocJSONBody))
	if hex.EncodeToString(sum[:]) != twilioDocJSONBodySHA || twilioMAC(key, twilioDocJSONURL) != twilioDocJSONSig {
		t.Fatal("fixture vector drifted")
	}
	target := strings.TrimPrefix(twilioDocJSONURL, "https://example.com")
	for _, contentType := range []string{"application/json", "application/json; charset=utf-8"} {
		event, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest(target, contentType, twilioDocJSONBody, twilioDocJSONSig), v, key, "connector-a", now)
		if err != nil || event.ID != "CA1234567890ABCDE" || !event.DigestReplay || !bytes.Contains(event.Envelope, []byte(twilioDocJSONBody)) {
			t.Fatalf("documented JSON vector (%q): %+v %v", contentType, event, err)
		}
	}
	altered := strings.Replace(twilioDocJSONBody, "+12349013030", "+12349013031", 1)
	alteredSum := sha256.Sum256([]byte(altered))
	alteredTarget := "/myapp?bodySHA256=" + hex.EncodeToString(alteredSum[:])
	upper := "/myapp?bodySHA256=" + strings.ToUpper(twilioDocJSONBodySHA)
	for name, tc := range map[string]struct{ target, body, signature string }{
		"wrong bodySHA256 for body":        {target, altered, twilioDocJSONSig},
		"bodySHA256 not signed":            {alteredTarget, altered, twilioDocJSONSig},
		"missing bodySHA256":               {"/myapp", twilioDocJSONBody, twilioMAC(key, "https://example.com/myapp")},
		"repeated bodySHA256":              {target + "&bodySHA256=" + twilioDocJSONBodySHA, twilioDocJSONBody, twilioMAC(key, twilioDocJSONURL+"&bodySHA256="+twilioDocJSONBodySHA)},
		"uppercase bodySHA256":             {upper, twilioDocJSONBody, twilioMAC(key, "https://example.com"+upper)},
		"re-encoded URL":                   {"/my%61pp?bodySHA256=" + twilioDocJSONBodySHA, twilioDocJSONBody, twilioDocJSONSig},
		"extra query":                      {target + "&x=1", twilioDocJSONBody, twilioDocJSONSig},
		"wrong token":                      {target, twilioDocJSONBody, twilioMAC([]byte("54321"), twilioDocJSONURL)},
		"missing header":                   {target, twilioDocJSONBody, ""},
		"non-base64 header":                {target, twilioDocJSONBody, strings.Repeat("*", 28)},
		"signature over URL and body JSON": {target, twilioDocJSONBody, twilioMAC(key, twilioDocJSONURL+twilioDocJSONBody)},
	} {
		_, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest(tc.target, "application/json", tc.body, tc.signature), v, key, "connector-a", now)
		if err == nil {
			t.Fatalf("%s: accepted", name)
		}
		requireTriggerStatus(t, err, http.StatusUnauthorized)
	}
	_, err := readFixtureEvent(httptest.NewRecorder(), twilioRequest(target, "application/json", twilioDocJSONBody, twilioDocJSONSig), twilioVendor("https://example.com:8443", "/Caller", "+12349013030"), key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
}

func TestTriggerTwilioAdapterConfiguration(t *testing.T) {
	key, now := []byte(twilioFixtureToken), time.Unix(1_800_000_000, 0)
	request := func() *http.Request {
		return twilioRequest("/myapp", "application/x-www-form-urlencoded", twilioDocFormBody, twilioDocFormSig)
	}
	if _, err := readFixtureEvent(httptest.NewRecorder(), request(), twilioVendor("https://mycompany.com", "/Digits", "1234"), key, "connector-a", now); err != nil {
		t.Fatal(err)
	}
	for name, change := range map[string]func(*Vendor){
		"missing public URL":   func(v *Vendor) { v.PublicURL = "" },
		"relative public URL":  func(v *Vendor) { v.PublicURL = "/mycompany" },
		"non-http public URL":  func(v *Vendor) { v.PublicURL = "ftp://mycompany.com" },
		"public URL query":     func(v *Vendor) { v.PublicURL = "https://mycompany.com?x=1" },
		"public URL fragment":  func(v *Vendor) { v.PublicURL = "https://mycompany.com#x" },
		"public URL userinfo":  func(v *Vendor) { v.PublicURL = "https://user:pass@mycompany.com" },
		"public URL slash":     func(v *Vendor) { v.PublicURL = "https://mycompany.com/" },
		"public URL no host":   func(v *Vendor) { v.PublicURL = "https://" },
		"public URL control":   func(v *Vendor) { v.PublicURL = "https://mycompany.com/\n" },
		"prefix":               func(v *Vendor) { v.Prefix = "sha1=" },
		"hex encoding":         func(v *Vendor) { v.Encoding = "hex" },
		"default encoding":     func(v *Vendor) { v.Encoding = "" },
		"github identity":      func(v *Vendor) { v.IdentitySource = "github-headers" },
		"public URL elsewhere": func(v *Vendor) { *v = rawVendor(); v.PublicURL = "https://mycompany.com" },
	} {
		v := twilioVendor("https://mycompany.com", "/Digits", "1234")
		change(&v)
		_, err := readFixtureEvent(httptest.NewRecorder(), request(), v, key, "connector-a", now)
		if err == nil {
			t.Fatalf("%s: accepted", name)
		}
		requireTriggerStatus(t, err, http.StatusServiceUnavailable)
	}
}
