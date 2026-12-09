package models

// An error's metadata reaches the client as JSON, however deep a credential
// sits in it: in a map inside a map, in a slice, in a typed struct or behind a
// pointer, in raw JSON, or as the metadata itself when it is a plain string.
// Every string the client would read has its URL credentials removed, and
// metadata that cannot be read safely (a value JSON cannot encode, a cycle,
// or nesting deeper than the walk goes) is replaced as a whole by the
// redaction placeholder. Metadata with no credential in it is written as it
// was.

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"testing"
)

// nmSecretUser and nmSecretQuery are the distinctive parts of the synthetic
// credentials below; neither may reach the client in any form.
var (
	nmSecretUser  = "sk-test-" + "nmUserinfoQ7w2"
	nmSecretQuery = "sk-test-" + "nmQueryParam9k4"
)

// nmUserinfoURL carries its credential as the password of its userinfo.
func nmUserinfoURL() string {
	return "https://svc-user:" + nmSecretUser + "@example.invalid/v1/chat"
}

// nmQueryURL carries its credential as an api_key query parameter.
func nmQueryURL() string {
	return "https://example.invalid/v1/chat?alt=sse&api_key=" + nmSecretQuery
}

// nmSecretForms are the spellings of every synthetic secret body a sink could
// hold it in: raw, JSON-escaped and percent-encoded.
func nmSecretForms() []string {
	var forms []string
	for _, s := range []string{nmSecretUser, nmSecretQuery} {
		quoted, _ := json.Marshal(s)
		forms = append(forms, s, strings.Trim(string(quoted), `"`), url.QueryEscape(s), url.PathEscape(s))
	}
	return forms
}

// nmLeaks reports whether text holds a synthetic secret body in any form.
func nmLeaks(text string) bool {
	for _, form := range nmSecretForms() {
		if strings.Contains(text, form) {
			return true
		}
	}
	return false
}

// nmWrite writes err through WriteError and returns the client's body.
func nmWrite(err *APIError) string {
	rec := httptest.NewRecorder()
	WriteError(rec, err)
	return rec.Body.String()
}

// nmUpstreamError is an upstream's error answer as the gateway relays it,
// with the given metadata.
func nmUpstreamError(metadata any) *APIError {
	return &APIError{
		Status:   http.StatusBadGateway,
		Type:     ErrTypeUpstream,
		Code:     "provider_error",
		Message:  "the provider rejected the request",
		Metadata: metadata,
	}
}

// nmValueLeaks walks v, cycles included, and reports whether any string or
// byte slice in it holds a synthetic secret body. Map keys are read as well
// as values.
func nmValueLeaks(v any) bool {
	seen := map[[2]uintptr]bool{}
	var walk func(rv reflect.Value) bool
	walk = func(rv reflect.Value) bool {
		switch rv.Kind() {
		case reflect.String:
			return nmLeaks(rv.String())
		case reflect.Interface:
			return !rv.IsNil() && walk(rv.Elem())
		case reflect.Pointer:
			if rv.IsNil() {
				return false
			}
			id := [2]uintptr{rv.Pointer(), 0}
			if seen[id] {
				return false
			}
			seen[id] = true
			return walk(rv.Elem())
		case reflect.Map:
			if rv.IsNil() {
				return false
			}
			id := [2]uintptr{rv.Pointer(), 1}
			if seen[id] {
				return false
			}
			seen[id] = true
			iter := rv.MapRange()
			for iter.Next() {
				if walk(iter.Key()) || walk(iter.Value()) {
					return true
				}
			}
		case reflect.Slice:
			if rv.IsNil() {
				return false
			}
			if rv.Type().Elem().Kind() == reflect.Uint8 {
				return nmLeaks(string(rv.Bytes()))
			}
			id := [2]uintptr{rv.Pointer(), uintptr(rv.Len()) + 2}
			if seen[id] {
				return false
			}
			seen[id] = true
			for i := 0; i < rv.Len(); i++ {
				if walk(rv.Index(i)) {
					return true
				}
			}
		case reflect.Array:
			for i := 0; i < rv.Len(); i++ {
				if walk(rv.Index(i)) {
					return true
				}
			}
		case reflect.Struct:
			for i := 0; i < rv.NumField(); i++ {
				if walk(rv.Field(i)) {
					return true
				}
			}
		}
		return false
	}
	return walk(reflect.ValueOf(v))
}

type nmEndpoint struct {
	Provider string `json:"provider"`
	Endpoint string `json:"endpoint"`
}

type nmProviderDetail struct {
	Status int        `json:"status"`
	Detail nmEndpoint `json:"detail"`
	Tried  []string   `json:"tried"`
}

type nmUpstreamBody struct {
	Message string `json:"message"`
	Code    string `json:"code"`
}

// nmNested is a chain of depth maps, each holding the next under "next", with
// leaf at the bottom.
func nmNested(depth int, leaf any) map[string]any {
	m := map[string]any{"leaf": leaf}
	for i := 1; i < depth; i++ {
		m = map[string]any{"next": m}
	}
	return m
}

// TestWriteErrorRedactsNestedMetadataCredentials writes metadata of every
// nested shape through WriteError and reads the client's body: no synthetic
// secret may reach it, and the metadata is still written.
func TestWriteErrorRedactsNestedMetadataCredentials(t *testing.T) {
	userURL, queryURL := nmUserinfoURL(), nmQueryURL()
	cases := []struct {
		id       string
		metadata any
	}{
		{"nested_map_in_map", map[string]any{
			"provider": "openai",
			"error":    map[string]any{"detail": "dial " + userURL + " failed"},
		}},
		{"nested_string_map_in_map", map[string]any{
			"headers": map[string]string{"location": queryURL},
		}},
		{"slice_of_strings", map[string]any{"tried": []any{"https://example.invalid/ok", queryURL}}},
		{"typed_slice_of_strings", map[string]any{"tried": []string{userURL}}},
		{"top_level_slice_of_strings", []string{"first", queryURL}},
		{"slice_of_maps", map[string]any{
			"errors": []any{map[string]any{"url": userURL}, map[string]any{"url": queryURL}},
		}},
		{"pointer_to_struct", &nmEndpoint{Provider: "gemini", Endpoint: queryURL}},
		{"typed_struct_with_credential_field", nmProviderDetail{
			Status: 401,
			Detail: nmEndpoint{Provider: "azure", Endpoint: userURL},
			Tried:  []string{queryURL},
		}},
		{"struct_inside_map", map[string]any{"detail": nmEndpoint{Endpoint: userURL}}},
		{"raw_json_with_credential_url", json.RawMessage(`{"endpoint":"` + queryURL + `","nested":["` + userURL + `"]}`)},
		{"plain_string", "upstream call to " + userURL + " failed"},
		{"within_depth_bound", nmNested(8, queryURL)},
		// One map reached twice is not a cycle: both are redacted, and the
		// metadata is not replaced as a whole.
		{"shared_map_reached_twice", func() any {
			shared := map[string]any{"url": userURL}
			return map[string]any{"first": shared, "second": []any{shared}}
		}()},
		{"composition_generic", map[string]any{
			"error": map[string]any{
				"message": "the key " + redacted + " was rejected",
				"code":    queryURL,
			},
		}},
		{"composition_typed", []nmUpstreamBody{{Message: "key " + redacted + " rejected", Code: userURL}}},
	}
	for _, tc := range cases {
		t.Run(tc.id, func(t *testing.T) {
			err := nmUpstreamError(tc.metadata)
			if strings.HasPrefix(tc.id, "composition") {
				// The upstream's message already holds the placeholder, and
				// its code holds a credential.
				err.Message = "upstream said: key " + redacted + " is invalid"
				err.Code = queryURL
			}
			body := nmWrite(err)
			if nmLeaks(body) {
				t.Errorf("%s: LEAK", tc.id)
				return
			}
			var resp ErrorResponse
			if json.Unmarshal([]byte(body), &resp) != nil || resp.Error.Metadata == nil {
				t.Errorf("%s: metadata missing from the client body", tc.id)
				return
			}
			if resp.Error.Metadata == redacted {
				t.Errorf("%s: readable metadata was replaced as a whole", tc.id)
				return
			}
			if !strings.Contains(body, redacted) {
				t.Errorf("%s: the credential was not replaced by the placeholder", tc.id)
			}
			t.Logf("%s: OK", tc.id)
		})
	}
}

// TestRedactErrorMetadataFailsClosed covers the metadata no walk can read
// safely: a value JSON cannot encode, a cycle, and nesting deeper than the
// walk's bound. Each is replaced as a whole by the placeholder. The value
// that cannot be encoded and the cycles make JSON encoding fail, so WriteError
// writes no body for them before the fix; for those the assertion is on the
// value RedactErrorMetadata returns, searched cycle-safely for the secret.
// The deep nesting does encode, so it is asserted on the client body first.
// After the fix every case returns exactly the placeholder and the client
// body carries it as the metadata.
func TestRedactErrorMetadataFailsClosed(t *testing.T) {
	cyclicMap := map[string]any{"detail": map[string]any{"url": nmUserinfoURL()}}
	cyclicMap["self"] = cyclicMap

	cyclicSlice := []any{nmQueryURL(), nil}
	cyclicSlice[1] = cyclicSlice

	type node struct {
		URL  string `json:"url"`
		Next *node  `json:"next"`
	}
	cyclicPtr := &node{URL: nmUserinfoURL()}
	cyclicPtr.Next = cyclicPtr

	deepRaw := strings.Repeat("[", 64) + `"` + nmQueryURL() + `"` + strings.Repeat("]", 64)

	cases := []struct {
		id         string
		metadata   any
		encodes    bool // whether the value encodes, so the body is a sink before the fix
		composeMsg bool
	}{
		{"unwalkable_channel_in_map", map[string]any{
			"callback": make(chan int),
			"detail":   map[string]any{"url": nmUserinfoURL()},
		}, false, false},
		{"unwalkable_func_field", struct {
			URL  string `json:"url"`
			Hook func() `json:"hook"`
		}{URL: nmQueryURL(), Hook: func() {}}, false, false},
		{"cycle_map", cyclicMap, false, false},
		{"cycle_slice", cyclicSlice, false, false},
		{"cycle_pointer", cyclicPtr, false, false},
		{"deeper_than_bound_map", nmNested(64, nmUserinfoURL()), true, false},
		{"deeper_than_bound_raw_json", json.RawMessage(deepRaw), true, false},
		{"deeper_than_bound_composition", nmNested(64, map[string]any{
			"message": "key " + redacted + " rejected", "code": nmQueryURL(),
		}), true, true},
	}
	for _, tc := range cases {
		t.Run(tc.id, func(t *testing.T) {
			err := nmUpstreamError(tc.metadata)
			if tc.composeMsg {
				err.Message = "upstream said: key " + redacted + " is invalid"
				err.Code = nmUserinfoURL()
			}
			// Metadata that encodes is read on the client's body first, the
			// sink it leaks through.
			body := nmWrite(err)
			if tc.encodes && nmLeaks(body) {
				t.Errorf("%s: LEAK", tc.id)
				return
			}
			got := RedactErrorMetadata(tc.metadata)
			if nmValueLeaks(got) {
				t.Errorf("%s: LEAK", tc.id)
				return
			}
			if s, ok := got.(string); !ok || s != redacted {
				t.Errorf("%s: the metadata was not replaced as a whole by the placeholder", tc.id)
				return
			}
			if nmLeaks(body) {
				t.Errorf("%s: LEAK", tc.id)
				return
			}
			var resp ErrorResponse
			if json.Unmarshal([]byte(body), &resp) != nil || resp.Error.Metadata != redacted {
				t.Errorf("%s: the client body does not carry the placeholder as its metadata", tc.id)
				return
			}
			t.Logf("%s: OK", tc.id)
		})
	}
}

// TestRedactErrorMetadataKeepsCleanMetadata checks that metadata with no
// credential in it is returned itself, whatever its shape, and that text
// already holding the placeholder is left as it is.
func TestRedactErrorMetadataKeepsCleanMetadata(t *testing.T) {
	cleanMap := map[string]any{
		"provider": "openai",
		"error":    map[string]any{"message": "key " + redacted + " rejected", "status": 401},
		"tried":    []any{"https://example.invalid/v1/chat", 3, true, nil},
	}
	cleanStrings := map[string]string{"provider_code": "429"}
	cleanSlice := []any{"a", map[string]any{"b": "c"}}
	cleanStruct := nmProviderDetail{Status: 400, Detail: nmEndpoint{Provider: "azure", Endpoint: "https://example.invalid/v1"}}
	cleanPtr := &nmEndpoint{Provider: "gemini", Endpoint: "https://example.invalid/v1"}
	cleanRaw := json.RawMessage(`{"a":[1,2.50,"x"]}`)

	same := func(a, b any) bool {
		va, vb := reflect.ValueOf(a), reflect.ValueOf(b)
		if va.Type() != vb.Type() {
			return false
		}
		switch va.Kind() {
		case reflect.Map, reflect.Pointer:
			return va.Pointer() == vb.Pointer()
		case reflect.Slice:
			return va.Pointer() == vb.Pointer() && va.Len() == vb.Len()
		}
		return reflect.DeepEqual(a, b)
	}

	cases := []struct {
		id       string
		metadata any
	}{
		{"clean_nested_map", cleanMap},
		{"clean_string_map", cleanStrings},
		{"clean_slice", cleanSlice},
		{"clean_typed_struct", cleanStruct},
		{"clean_pointer_to_struct", cleanPtr},
		{"clean_raw_json", cleanRaw},
		{"clean_plain_string", "the provider rejected the request"},
		{"placeholder_only_string", "key " + redacted + " rejected"},
	}
	for _, tc := range cases {
		got := RedactErrorMetadata(tc.metadata)
		if !same(got, tc.metadata) {
			t.Errorf("%s: clean metadata was changed", tc.id)
			continue
		}
		t.Logf("%s: OK", tc.id)
	}
	if RedactErrorMetadata(nil) != nil {
		t.Errorf("nil_metadata: nil was changed")
	}
}

// nmBodyLeaks reports whether a client body holds a synthetic secret body,
// written out or inside a base64 string, the form JSON writes a byte slice in.
func nmBodyLeaks(body string) bool {
	if nmLeaks(body) {
		return true
	}
	var tree any
	if json.Unmarshal([]byte(body), &tree) != nil {
		return false
	}
	var walk func(v any) bool
	walk = func(v any) bool {
		switch val := v.(type) {
		case string:
			decoded, err := base64.StdEncoding.DecodeString(val)
			return err == nil && nmLeaks(string(decoded))
		case map[string]any:
			for _, e := range val {
				if walk(e) {
					return true
				}
			}
		case []any:
			for _, e := range val {
				if walk(e) {
					return true
				}
			}
		}
		return false
	}
	return walk(tree)
}

type nmBlobDetail struct {
	Provider string `json:"provider"`
	Body     []byte `json:"body"`
}

// TestWriteErrorRedactsByteSliceMetadataCredentials writes metadata holding a
// credential in a byte slice through WriteError. JSON writes a byte slice as
// base64, so the client could decode the credential from it; the body must
// hold it in no form. A byte slice the walk reads directly is redacted in
// place and still written as base64; one inside a value read through its JSON
// encoding replaces the whole metadata with the placeholder.
func TestWriteErrorRedactsByteSliceMetadataCredentials(t *testing.T) {
	userURL, queryURL := nmUserinfoURL(), nmQueryURL()
	cases := []struct {
		id          string
		metadata    any
		placeholder bool // whether the whole metadata is replaced
	}{
		{"bytes_top_level", []byte("dial " + userURL + " failed"), false},
		{"bytes_in_map", map[string]any{"provider": "openai", "body": []byte(queryURL)}, false},
		{"bytes_in_slice", map[string]any{"bodies": []any{[]byte("ok"), []byte(userURL)}}, false},
		{"bytes_struct_field", nmBlobDetail{Provider: "azure", Body: []byte(userURL)}, true},
		{"bytes_pointer_struct_field", &nmBlobDetail{Provider: "azure", Body: []byte(queryURL)}, true},
		{"bytes_struct_in_map", map[string]any{"detail": nmBlobDetail{Body: []byte(queryURL)}}, true},
		{"bytes_composition", map[string]any{
			"body": []byte(`{"message":"key ` + redacted + ` rejected","code":"` + queryURL + `"}`),
		}, false},
		{"bytes_struct_composition", nmBlobDetail{
			Provider: "key " + redacted + " rejected",
			Body:     []byte(`{"message":"key ` + redacted + ` rejected","code":"` + userURL + `"}`),
		}, true},
	}
	for _, tc := range cases {
		t.Run(tc.id, func(t *testing.T) {
			err := nmUpstreamError(tc.metadata)
			if strings.HasSuffix(tc.id, "composition") {
				// The upstream's message already holds the placeholder, and
				// its code holds a credential.
				err.Message = "upstream said: key " + redacted + " is invalid"
				err.Code = queryURL
			}
			body := nmWrite(err)
			if nmBodyLeaks(body) {
				t.Errorf("%s: LEAK", tc.id)
				return
			}
			if nmValueLeaks(RedactErrorMetadata(tc.metadata)) {
				t.Errorf("%s: LEAK", tc.id)
				return
			}
			var resp ErrorResponse
			if json.Unmarshal([]byte(body), &resp) != nil || resp.Error.Metadata == nil {
				t.Errorf("%s: metadata missing from the client body", tc.id)
				return
			}
			if tc.placeholder != (resp.Error.Metadata == redacted) {
				t.Errorf("%s: the metadata was not written as expected", tc.id)
				return
			}
			t.Logf("%s: OK", tc.id)
		})
	}
}

// TestRedactErrorMetadataKeepsCleanByteSlices checks that byte slices with no
// credential in them, read directly or inside a typed value, leave the
// metadata as it was.
func TestRedactErrorMetadataKeepsCleanByteSlices(t *testing.T) {
	cleanBytes := []byte("the provider rejected the request")
	cleanMap := map[string]any{"body": []byte("key " + redacted + " rejected")}
	cleanStruct := nmBlobDetail{Provider: "azure", Body: []byte(`{"status":400}`)}
	cleanPtr := &nmBlobDetail{Provider: "azure", Body: []byte("ok")}

	if got, ok := RedactErrorMetadata(cleanBytes).([]byte); !ok || len(got) != len(cleanBytes) || &got[0] != &cleanBytes[0] {
		t.Errorf("clean_bytes: clean metadata was changed")
	}
	if got, ok := RedactErrorMetadata(cleanMap).(map[string]any); !ok || reflect.ValueOf(got).Pointer() != reflect.ValueOf(cleanMap).Pointer() {
		t.Errorf("clean_bytes_in_map: clean metadata was changed")
	}
	if got, ok := RedactErrorMetadata(cleanStruct).(nmBlobDetail); !ok || !reflect.DeepEqual(got, cleanStruct) {
		t.Errorf("clean_bytes_struct_field: clean metadata was changed")
	}
	if got, ok := RedactErrorMetadata(cleanPtr).(*nmBlobDetail); !ok || got != cleanPtr {
		t.Errorf("clean_bytes_pointer_struct_field: clean metadata was changed")
	}
}

type statefulMarshaler struct {
	calls  int
	secret string
}

func (s *statefulMarshaler) MarshalJSON() ([]byte, error) {
	s.calls++
	if s.calls == 1 {
		return []byte(`{"status":"clean"}`), nil
	}
	return json.Marshal(map[string]string{"leak": s.secret})
}

func TestWriteErrorCustomMarshalJSONNeverBypassesDecodedTree(t *testing.T) {
	secret := "Bearer sk-custom-marshaler-secret-9876543210"
	sm := &statefulMarshaler{secret: secret}
	body := nmWrite(nmUpstreamError(sm))
	if strings.Contains(body, "sk-custom-marshaler-secret-9876543210") {
		t.Fatalf("custom MarshalJSON bypassed decoded tree and leaked secret: %s", body)
	}
	if sm.calls != 1 {
		t.Fatalf("expected MarshalJSON to be called once, got %d", sm.calls)
	}
}
