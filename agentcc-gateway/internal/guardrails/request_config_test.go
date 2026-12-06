package guardrails

import (
	"math"
	"net/http"
	"net/url"
	"testing"
)

// A configured retry count above MaxRetries is capped, so one plus the
// retries can never overflow to no attempt; a negative one stays negative,
// the configuration problem it was.
func TestRetryCount(t *testing.T) {
	for _, tc := range []struct {
		name string
		in   interface{}
		want int
		ok   bool
	}{
		{"zero", 0, 0, true},
		{"int", 3, 3, true},
		{"float", 2.0, 2, true},
		{"fraction", 2.7, 2, true},
		{"at the cap", MaxRetries, MaxRetries, true},
		{"largest int", math.MaxInt, MaxRetries, true},
		{"huge float", 1e300, MaxRetries, true},
		{"infinity", math.Inf(1), MaxRetries, true},
		{"negative int", -1, -1, true},
		{"smallest int", math.MinInt, math.MinInt, true},
		{"negative float", -1.0, -1, true},
		{"negative infinity", math.Inf(-1), -1, true},
		{"not a number", math.NaN(), -1, true},
		{"small negative fraction", -0.5, 0, true},
		// YAML decodes a whole number above the largest int64 as a uint64.
		{"uint64 above the largest int64", uint64(math.MaxInt64) + 1, MaxRetries, true},
		{"largest uint64", uint64(math.MaxUint64), MaxRetries, true},
		{"small uint64", uint64(2), 2, true},
		{"int64", int64(4), 4, true},
		{"large int64", int64(math.MaxInt64), MaxRetries, true},
		{"negative int64", int64(-3), -1, true},
		{"string", "3", 0, false},
		{"missing", nil, 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := RetryCount(tc.in)
			if got != tc.want || ok != tc.ok {
				t.Fatalf("RetryCount(%v) = %d, %v; want %d, %v", tc.in, got, ok, tc.want, tc.ok)
			}
			if ok && got >= 0 && 1+got <= 0 {
				t.Fatalf("RetryCount(%v) = %d leaves no attempt", tc.in, got)
			}
		})
	}
}

// A port outside 1-65535 parses (Go checks only that it is digits) but no
// request can reach it; no port at all is the scheme's default.
func TestValidPort(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want bool
	}{
		{"https://synthetic.example.test", true},
		{"https://synthetic.example.test:443/x", true},
		{"http://synthetic.example.test:1", true},
		{"http://synthetic.example.test:65535", true},
		{"http://[::1]:8080", true},
		{"http://synthetic.example.test:0", false},
		{"http://synthetic.example.test:65536", false},
		{"http://synthetic.example.test:99999", false},
		{"http://synthetic.example.test:99999999999999999999", false},
	} {
		u, err := url.Parse(tc.raw)
		if err != nil {
			t.Fatalf("%s: %v", tc.raw, err)
		}
		if got := ValidPort(u); got != tc.want {
			t.Errorf("ValidPort(%s) = %v, want %v", tc.raw, got, tc.want)
		}
	}
}

// Header names and values are judged as net/http judges them before it sends
// a request.
func TestValidHeaders(t *testing.T) {
	for name, want := range map[string]bool{
		"Authorization": true, "X-Api-Key": true, "x_custom.v1~": true,
		"": false, "X Header": false, "X-Header:": false, "X-Header\n": false, "Ünicode": false,
	} {
		if got := ValidHeaderName(name); got != want {
			t.Errorf("ValidHeaderName(%q) = %v, want %v", name, got, want)
		}
	}
	for value, want := range map[string]bool{
		"": true, "Bearer synthetic-key": true, "tab\tinside": true, "ünïcode": true,
		"line\nbreak": false, "carriage\rreturn": false, "nul\x00": false, "del\x7f": false,
	} {
		if got := ValidHeaderValue(value); got != want {
			t.Errorf("ValidHeaderValue(%q) = %v, want %v", value, got, want)
		}
	}
	if !ValidHeaders(http.Header{"Authorization": {"Bearer synthetic-key"}}) {
		t.Error("a usable header was refused")
	}
	if ValidHeaders(http.Header{"Authorization": {"Bearer synthetic\r\nX-Injected: 1"}}) {
		t.Error("a header value with a line break was accepted")
	}
	if ValidHeaders(http.Header{"Bad Name": {"v"}}) {
		t.Error("a header name with a space was accepted")
	}
}
