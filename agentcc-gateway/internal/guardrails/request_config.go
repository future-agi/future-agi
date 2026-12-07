package guardrails

import (
	"math"
	"net/http"
	"net/url"
	"strconv"
)

// What a check that calls a service of its own (a webhook, an external
// provider, the evaluation API) can be known, from its config alone, never to
// send: each is a configuration problem (see ConfigurationProblemCheck), not
// an outage fail_open could admit.

// MaxRetries caps a check's configured retry count. Each retry repeats a call
// within the check's own timeout, so more than a few never help; and a count
// near the largest int would overflow the number of attempts (one plus the
// retries) to zero or less, so that no attempt is made at all.
const MaxRetries = 10

// RetryCount reads a check's configured retry count: an int, an int64, a
// uint64 (YAML decodes a whole number above the largest int64 as one) or a
// float64 as a YAML or JSON config decodes it (its fraction dropped). A count
// above MaxRetries is capped at it. A negative count (NaN included) is kept
// negative: it leaves no attempt, which the check reports as a configuration
// problem. ok is false when v is none of these types, and the check keeps its
// default.
func RetryCount(v interface{}) (n int, ok bool) {
	switch x := v.(type) {
	case int:
		n = x
	case int64:
		switch {
		case x < 0:
			return -1, true
		case x >= MaxRetries:
			return MaxRetries, true
		}
		n = int(x)
	case uint64:
		// Never negative; a value above the largest int must not wrap to one.
		if x >= MaxRetries {
			return MaxRetries, true
		}
		n = int(x)
	case float64:
		switch {
		case math.IsNaN(x), x <= -1:
			return -1, true
		case x >= MaxRetries:
			return MaxRetries, true
		}
		n = int(x)
	default:
		return 0, false
	}
	if n > MaxRetries {
		n = MaxRetries
	}
	return n, true
}

// ValidPort reports whether u's port, when it names one, is a TCP port a
// request can be sent to: 1 to 65535. Go's URL parser checks only that a port
// is digits, so a URL with port 0 or 65536 parses and builds a request that
// fails at the dial on every call: a configuration problem, never an outage.
// A URL without a port (the scheme's default) is valid.
func ValidPort(u *url.URL) bool {
	port := u.Port()
	if port == "" {
		return true
	}
	n, err := strconv.Atoi(port)
	return err == nil && n >= 1 && n <= 65535
}

// ValidHeaderName reports whether name is a header field name net/http
// sends: a non-empty token (RFC 9110, section 5.6.2). A request carrying any
// other is refused by the transport before anything is sent.
func ValidHeaderName(name string) bool {
	if name == "" {
		return false
	}
	for i := 0; i < len(name); i++ {
		if !isTokenByte(name[i]) {
			return false
		}
	}
	return true
}

// ValidHeaderValue reports whether value is a header field value net/http
// sends: no control character but a horizontal tab (a CR or LF in a
// credential, for one). A request carrying any other is refused by the
// transport before anything is sent.
func ValidHeaderValue(value string) bool {
	for i := 0; i < len(value); i++ {
		if c := value[i]; (c < ' ' && c != '\t') || c == 0x7f {
			return false
		}
	}
	return true
}

// ValidHeaders reports whether every field of h, names and values, is one
// net/http sends.
func ValidHeaders(h http.Header) bool {
	for name, values := range h {
		if !ValidHeaderName(name) {
			return false
		}
		for _, value := range values {
			if !ValidHeaderValue(value) {
				return false
			}
		}
	}
	return true
}

// isTokenByte reports whether c may appear in a token: a letter, a digit or
// one of !#$%&'*+-.^_`|~.
func isTokenByte(c byte) bool {
	switch {
	case 'a' <= c && c <= 'z', 'A' <= c && c <= 'Z', '0' <= c && c <= '9':
		return true
	}
	switch c {
	case '!', '#', '$', '%', '&', '\'', '*', '+', '-', '.', '^', '_', '`', '|', '~':
		return true
	}
	return false
}
