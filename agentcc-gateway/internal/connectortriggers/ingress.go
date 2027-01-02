package connectortriggers

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha1"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// ReadVerifiedEvent authenticates unmodified bytes before decoding anything.
// The enclosing dispatcher must enforce canonical routing, ACLs, budgets, time
// limits and active endpoint ownership; this primitive deliberately cannot ack.
func ReadVerifiedEvent(w http.ResponseWriter, r *http.Request, v Vendor, key []byte, connector string, now func() time.Time) (VerifiedEvent, error) {
	var empty VerifiedEvent
	if !validVendor(v) || len(key) == 0 || !validID(connector) || now == nil {
		return empty, &Error{503, "trigger_unavailable"}
	}
	if r == nil || r.Body == nil {
		return empty, &Error{400, "invalid_body"}
	}
	encoding := r.Header.Values("Content-Encoding")
	if len(encoding) > 1 || (len(encoding) == 1 && encoding[0] != "" && !strings.EqualFold(encoding[0], "identity")) {
		return empty, &Error{415, "content_encoding_unsupported"}
	}
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, MaxBodyBytes))
	if err != nil {
		var capError *http.MaxBytesError
		if errors.As(err, &capError) {
			return empty, &Error{413, "body_too_large"}
		}
		return empty, &Error{400, "invalid_body"}
	}
	headers := r.Header.Values(v.Header)
	acceptedAt := now()
	// view is what identity pointers, filters and the envelope read: the raw
	// JSON bytes, or for a signed Twilio form a JSON object of its parameters.
	view := raw
	var signed []byte
	if v.Format == "twilio-sha1" {
		var form url.Values
		var ok bool
		form, signed, ok = twilioSignature(v, headers, key, raw, r)
		if !ok {
			return empty, &Error{401, "signature_invalid"}
		}
		if form != nil {
			if view, err = twilioFormView(form); err != nil {
				return empty, &Error{400, "invalid_body"}
			}
		}
	} else if len(headers) != 1 || !vendorSignature(v, headers[0], key, raw, acceptedAt, r.Header) {
		return empty, &Error{401, "signature_invalid"}
	}
	var data map[string]any
	decoder := json.NewDecoder(bytes.NewReader(view))
	decoder.UseNumber()
	var trailing any
	if decoder.Decode(&data) != nil || data == nil || decoder.Decode(&trailing) != io.EOF {
		return empty, &Error{400, "invalid_json"}
	}
	if v.Format == "slack-v0" && data["type"] == "url_verification" {
		// The answer repeats a value of the request: only to a JSON one.
		contentTypes := r.Header.Values("Content-Type")
		if len(contentTypes) != 1 {
			return empty, &Error{415, "content_type_unsupported"}
		}
		if media, _, err := mime.ParseMediaType(contentTypes[0]); err != nil || media != "application/json" {
			return empty, &Error{415, "content_type_unsupported"}
		}
		challenge, _ := data["challenge"].(string)
		if !validID(challenge) {
			return empty, &Error{400, "event_invalid"}
		}
		return VerifiedEvent{Challenge: challenge}, nil
	}
	id, _ := pointer(data, v.EventIDPointer).(string)
	event, _ := pointer(data, v.EventTypePointer).(string)
	headerIdentity := v.IdentitySource == "github-headers" || v.IdentitySource == "headers"
	if headerIdentity {
		idHeader, typeHeader := v.EventIDHeader, v.EventTypeHeader
		if v.IdentitySource == "github-headers" {
			idHeader, typeHeader = "X-GitHub-Delivery", "X-GitHub-Event"
		}
		if len(r.Header.Values(idHeader)) != 1 || len(r.Header.Values(typeHeader)) != 1 {
			return empty, &Error{400, "event_invalid"}
		}
		id, event = r.Header.Get(idHeader), r.Header.Get(typeHeader)
	}
	if !validID(id) || event != v.Event {
		return empty, &Error{400, "event_invalid"}
	}
	occurred := acceptedAt.UTC().Format(time.RFC3339)
	if v.OccurredAtPointer != "" {
		occurred, err = occurrence(pointer(data, v.OccurredAtPointer))
		if err != nil {
			return empty, &Error{400, "event_invalid"}
		}
	}
	envelope, err := json.Marshal(map[string]any{"event": v.Event, "connectorId": connector, "occurredAt": occurred, "data": json.RawMessage(view)})
	if err != nil {
		return empty, &Error{400, "event_invalid"}
	}
	if len(envelope) > MaxBodyBytes {
		return empty, &Error{413, "body_too_large"}
	}
	digest := sha256.Sum256(raw)
	if signed != nil {
		// Twilio joins names and values without separators, so a captured form
		// can be re-split into other parameters (and another ID) under the same
		// signature. Replay on what was signed, which every re-split shares.
		digest = sha256.Sum256(signed)
	}
	return VerifiedEvent{ID: id, Digest: hex.EncodeToString(digest[:]), Envelope: envelope, DigestReplay: headerIdentity || signed != nil, StickyReplay: headerIdentity || signed != nil || v.Format == "raw"}, nil
}

func validTriggerHeader(header string) bool {
	if header == "" || len(header) > 64 {
		return false
	}
	for _, c := range header {
		if !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || strings.ContainsRune("!#$%&'*+-.^_`|~", c)) {
			return false
		}
	}
	return true
}

func validVendor(v Vendor) bool {
	if v.Scheme != "hmac-sha256" || !validID(v.Event) || len(v.Event) > 128 || !validTriggerHeader(v.Header) {
		return false
	}
	if v.Format != "raw" && v.Format != "stripe-v1" && v.Format != "slack-v0" && v.Format != "twilio-sha1" {
		return false
	}
	if v.Encoding != "" && v.Encoding != "hex" && v.Encoding != "base64" {
		return false
	}
	if v.Encoding == "base64" && v.Format != "raw" && v.Format != "twilio-sha1" {
		return false
	}
	// twilio-sha1 signs the URL the vendor called, so it needs the configured
	// public base URL and fails closed without one; nothing else may carry it.
	if v.Format == "twilio-sha1" && (v.Prefix != "" || v.Encoding != "base64" || !validPublicURL(v.PublicURL)) {
		return false
	}
	if v.Format != "twilio-sha1" && v.PublicURL != "" {
		return false
	}
	if v.Format == "stripe-v1" && v.Prefix != "v1=" {
		return false
	}
	if v.Format == "slack-v0" && v.Prefix != "v0=" {
		return false
	}
	if v.IdentitySource == "headers" {
		if !validTriggerHeader(v.EventIDHeader) || !validTriggerHeader(v.EventTypeHeader) {
			return false
		}
	} else if v.EventIDHeader != "" || v.EventTypeHeader != "" {
		return false
	}
	if v.IdentitySource == "github-headers" || v.IdentitySource == "headers" {
		return (v.IdentitySource != "github-headers" || v.Format == "raw") && v.EventIDPointer == "/id" && v.EventTypePointer == "/type"
	}
	return v.IdentitySource == "" || v.IdentitySource == "payload"
}

// validPublicURL accepts an absolute http(s) base URL with an optional path
// prefix and nothing that could not be followed by a request path: no
// credentials, query, fragment, trailing slash or surrounding whitespace.
func validPublicURL(s string) bool {
	if s == "" || len(s) > 2048 || strings.TrimSpace(s) != s || strings.HasSuffix(s, "/") {
		return false
	}
	u, err := url.Parse(s)
	return err == nil && (u.Scheme == "https" || u.Scheme == "http") && u.Host != "" && u.User == nil && u.Opaque == "" &&
		u.RawQuery == "" && !u.ForceQuery && u.Fragment == "" && !strings.Contains(s, "#")
}

// twilioSignature checks X-Twilio-Signature: base64 HMAC-SHA1, keyed by the
// auth token, of the public URL exactly as requested (no decoding or
// re-encoding of path or query) followed by every form parameter sorted by
// name, each name immediately followed by its value. A JSON body is not
// appended; instead the signed URL's single bodySHA256 parameter must be the
// lowercase hex SHA-256 of the raw body. It returns the parsed form for a
// form body (nil for JSON) and the signed message, the replay identity.
// Repeated parameter names are refused: the page defines parameters as
// name/value pairs and gives no order for duplicates.
func twilioSignature(v Vendor, headers []string, key, raw []byte, r *http.Request) (url.Values, []byte, bool) {
	if len(headers) != 1 || len(headers[0]) != base64.StdEncoding.EncodedLen(sha1.Size) {
		return nil, nil, false
	}
	digest, err := base64.StdEncoding.Strict().DecodeString(headers[0])
	if err != nil || len(digest) != sha1.Size || base64.StdEncoding.EncodeToString(digest) != headers[0] {
		return nil, nil, false
	}
	if r.URL == nil || r.URL.IsAbs() || r.URL.Host != "" || r.URL.Opaque != "" || !strings.HasPrefix(r.URL.EscapedPath(), "/") {
		return nil, nil, false
	}
	contentTypes := r.Header.Values("Content-Type")
	if len(contentTypes) != 1 {
		return nil, nil, false
	}
	media, _, err := mime.ParseMediaType(contentTypes[0])
	if err != nil {
		return nil, nil, false
	}
	message := []byte(v.PublicURL + r.URL.RequestURI())
	var form url.Values
	switch media {
	case "application/x-www-form-urlencoded":
		if form, err = url.ParseQuery(string(raw)); err != nil {
			return nil, nil, false
		}
		names := make([]string, 0, len(form))
		for name, values := range form {
			if len(values) != 1 {
				return nil, nil, false
			}
			names = append(names, name)
		}
		slices.Sort(names)
		for _, name := range names {
			message = append(append(message, name...), form[name][0]...)
		}
	case "application/json":
		query, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil || len(query["bodySHA256"]) != 1 {
			return nil, nil, false
		}
		sum := sha256.Sum256(raw)
		if subtle.ConstantTimeCompare([]byte(query["bodySHA256"][0]), []byte(hex.EncodeToString(sum[:]))) != 1 {
			return nil, nil, false
		}
	default:
		return nil, nil, false
	}
	h := hmac.New(sha1.New, key)
	_, _ = h.Write(message)
	if !hmac.Equal(digest, h.Sum(nil)) {
		return nil, nil, false
	}
	return form, message, true
}

// twilioFormView turns verified form parameters into a JSON object of
// strings. Bytes that are not UTF-8 would be rewritten by JSON, so refuse them.
func twilioFormView(form url.Values) ([]byte, error) {
	object := make(map[string]string, len(form))
	for name, values := range form {
		if !utf8.ValidString(name) || !utf8.ValidString(values[0]) {
			return nil, errors.New("form parameter is not UTF-8")
		}
		object[name] = values[0]
	}
	return json.Marshal(object)
}

func macMatches(key, raw []byte, signature, encoding string) bool {
	var digest []byte
	var err error
	if encoding == "base64" {
		if len(signature) != base64.StdEncoding.EncodedLen(sha256.Size) {
			return false
		}
		digest, err = base64.StdEncoding.Strict().DecodeString(signature)
		if base64.StdEncoding.EncodeToString(digest) != signature {
			return false
		}
	} else {
		if len(signature) != sha256.Size*2 {
			return false
		}
		digest, err = hex.DecodeString(signature)
	}
	if err != nil || len(digest) != sha256.Size {
		return false
	}
	h := hmac.New(sha256.New, key)
	_, _ = h.Write(raw)
	return hmac.Equal(digest, h.Sum(nil))
}

func vendorSignature(v Vendor, header string, key, raw []byte, now time.Time, headers http.Header) bool {
	if len(header) == 0 || len(header) > 4096 {
		return false
	}
	if v.Format == "raw" {
		return strings.HasPrefix(header, v.Prefix) && macMatches(key, raw, strings.TrimPrefix(header, v.Prefix), v.Encoding)
	}
	if v.Format == "slack-v0" {
		timestamps := headers.Values("X-Slack-Request-Timestamp")
		if len(timestamps) != 1 || !freshTimestamp(timestamps[0], now) || !strings.HasPrefix(header, "v0=") {
			return false
		}
		message := append([]byte("v0:"+timestamps[0]+":"), raw...)
		return macMatches(key, message, strings.TrimPrefix(header, "v0="), "hex")
	}
	parts := strings.Split(header, ",")
	if len(parts) > 16 {
		return false
	}
	var timestamp string
	var signatures []string
	for _, part := range parts {
		name, value, ok := strings.Cut(part, "=")
		if !ok {
			return false
		}
		switch name {
		case "t":
			if timestamp != "" || value == "" {
				return false
			}
			timestamp = value
		case "v1":
			if len(value) != 64 || len(signatures) == 8 {
				return false
			}
			if _, err := hex.DecodeString(value); err != nil {
				return false
			}
			signatures = append(signatures, value)
		}
	}
	if !freshTimestamp(timestamp, now) {
		return false
	}
	message := append([]byte(timestamp+"."), raw...)
	matched := false
	for _, signature := range signatures {
		matched = macMatches(key, message, signature, "hex") || matched
	}
	return matched
}

func freshTimestamp(timestamp string, now time.Time) bool {
	ts, err := strconv.ParseInt(timestamp, 10, 64)
	if err != nil || ts < 0 || strconv.FormatInt(ts, 10) != timestamp {
		return false
	}
	n := now.Unix()
	return !((ts < n && uint64(n)-uint64(ts) > 300) || (ts >= n && uint64(ts)-uint64(n) > 300))
}

func pointer(value any, path string) any {
	if len(path) == 0 || len(path) > 256 || path[0] != '/' {
		return nil
	}
	for _, field := range strings.Split(path[1:], "/") {
		for i := 0; i < len(field); i++ {
			if field[i] == '~' {
				if i+1 >= len(field) || (field[i+1] != '0' && field[i+1] != '1') {
					return nil
				}
				i++
			}
		}
		field = strings.ReplaceAll(strings.ReplaceAll(field, "~1", "/"), "~0", "~")
		switch current := value.(type) {
		case map[string]any:
			value = current[field]
		case []any:
			i, err := strconv.Atoi(field)
			if err != nil || i < 0 || i >= len(current) || strconv.Itoa(i) != field {
				return nil
			}
			value = current[i]
		default:
			return nil
		}
	}
	return value
}

func occurrence(value any) (string, error) {
	var at time.Time
	var err error
	switch value := value.(type) {
	case json.Number:
		var seconds int64
		seconds, err = value.Int64()
		if seconds < 0 || seconds > 253402300799 {
			return "", &Error{400, "event_invalid"}
		}
		at = time.Unix(seconds, 0)
	case string:
		at, err = time.Parse(time.RFC3339, value)
	default:
		return "", &Error{400, "event_invalid"}
	}
	if err != nil || at.UTC().Year() < 0 || at.UTC().Year() > 9999 {
		return "", &Error{400, "event_invalid"}
	}
	return at.UTC().Format(time.RFC3339), nil
}
