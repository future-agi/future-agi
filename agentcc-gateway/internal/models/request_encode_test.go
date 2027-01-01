package models

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/testutil/allocated"
)

// encodeCases are requests whose encoding is not simply what the caller sent.
var encodeCases = map[string]string{
	"plain":                  `{"model":"m","messages":[{"role":"user","content":"hi"}]}`,
	"html characters":        `{"model":"a<b>&c","messages":[{"role":"user","content":"<b>&amp;</b>"}]}`,
	"escaped html":           `{"model":"m","messages":[{"role":"user","content":"\u003cb\u003e\u003Cb\u003E"}]}`,
	"line separators":        "{\"model\":\"m\u2028\",\"messages\":[{\"role\":\"user\",\"content\":\"a\u2028b\u2029c\\u2028\"}]}",
	"invalid UTF-8":          "{\"model\":\"m\xff\",\"user\":\"u\xc3\",\"messages\":[{\"role\":\"user\",\"content\":\"a\xffb\xe2\x80\"}],\"x\":\"\xfe\"}",
	"lone surrogate":         `{"model":"\ud800","messages":[{"role":"user","content":"\udc00"}]}`,
	"spaces":                 "{ \"model\" : \"m\" ,\n \"messages\" : [ { \"role\" : \"user\" , \"content\" : [ { \"type\" : \"text\" ,\t\"text\" : \" a  b \" } ] } ] , \"x\" : { \"y\" : [ 1 , 2 ] } }",
	"unknown fields":         `{"zeta":{"b":1,"a":"<&>"},"model":"m","messages":[{"role":"user","content":"hi"}],"Alpha":[1.0,1e3,-0],"alpha":null}`,
	"unknown and known":      `{"model":"m","messages":[{"role":"user","content":"hi"}],"parallel_tool_calls":false,"x":1}`,
	"duplicate keys":         `{"model":"a","model":"b","x":1,"x":2,"messages":[{"role":"user","content":{"k":1,"k":2},"content":[{"type":"text","text":"1","text":"2"}]}]}`,
	"other spelling":         `{"Model":"m","MESSAGES":[{"Role":"user","Content":"hi"}]}`,
	"large numbers":          `{"model":"m","messages":[{"role":"user","content":[{"n":12345678901234567890123,"f":1.10,"e":1E+2}]}],"seed":9007199254740993}`,
	"tools and calls":        `{"model":"m","tools":[{"type":"function","function":{"name":"f","parameters":{ "type" : "object" ,"x":"<"}}},{"type":"custom","custom":{"name":"c"}},{"type":"web_search"}],"tool_choice":{"type":"function","function":{"name":"f"}},"messages":[{"role":"assistant","content":null,"tool_calls":[{"id":"1","type":"function","function":{"name":"f","arguments":"{\"a\":\"<\"}"}},{"id":"2","type":"custom","custom":{"name":"c","input":"&"}}]},{"role":"tool","tool_call_id":"1","content":""}]}`,
	"reasoning":              `{"model":"m","messages":[{"role":"assistant","content":"a","reasoning":"<r>","reasoning_details":[{"t": "<"}],"thinking_blocks":[{"thinking":"&"}],"function_call":{"name":"f","arguments":"{}"}}]}`,
	"no messages":            `{"model":"m"}`,
	"null messages":          `{"model":"m","messages":null}`,
	"empty messages":         `{"model":"m","messages":[]}`,
	"null message":           `{"model":"m","messages":[null]}`,
	"null content":           `{"model":"m","messages":[{"role":"user","content":null}]}`,
	"no content":             `{"model":"m","messages":[{"role":"user"}]}`,
	"two messages":           `{"model":"m","messages":[{"role":"user","content":"a"},{"role":"user","content":"b"}]}`,
	"two messages, reversed": `{"model":"m","messages":[{"role":"user","content":"b"},{"role":"user","content":"a"}]}`,
	"one message of both":    `{"model":"m","messages":[{"role":"user","content":"ab"}]}`,
}

func decodeCase(t *testing.T, body string) *ChatCompletionRequest {
	t.Helper()
	var req ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatal(err)
	}
	return &req
}

// A request that is sent is encoded with a direct call of its MarshalJSON.
func TestRequestMarshalJSONIsWhatJSONMarshalGives(t *testing.T) {
	for name, body := range encodeCases {
		t.Run(name, func(t *testing.T) {
			req := decodeCase(t, body)
			want, err := json.Marshal(req)
			if err != nil {
				t.Fatal(err)
			}
			got, err := req.MarshalJSON()
			if err != nil || !bytes.Equal(got, want) {
				t.Errorf("MarshalJSON = %q, %v\nwant %q", got, err, want)
			}
		})
	}

	t.Run("built here, not decoded", func(t *testing.T) {
		req := &ChatCompletionRequest{
			Model:    "m",
			Messages: []Message{{Role: "a\xffb", Content: json.RawMessage(" [ {\"text\" :\"<\u2028\xff\"} ] ")}, {}},
			Extra:    map[string]json.RawMessage{"x": json.RawMessage(" { \"a\" : \"&\" } "), "model": json.RawMessage(`"other"`), "null": nil},
		}
		want, err := json.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		if got, err := req.MarshalJSON(); err != nil || !bytes.Equal(got, want) {
			t.Errorf("MarshalJSON = %q, %v\nwant %q", got, err, want)
		}
	})

	for name, req := range invalidRequests() {
		t.Run(name, func(t *testing.T) {
			if got, err := req.MarshalJSON(); err == nil {
				t.Errorf("MarshalJSON = %q, want an error", got)
			}
		})
	}
}

func invalidRequests() map[string]*ChatCompletionRequest {
	return map[string]*ChatCompletionRequest{
		"invalid content": {Messages: []Message{{Content: json.RawMessage(`{"a":`)}}},
		"invalid extra":   {Extra: map[string]json.RawMessage{"x": json.RawMessage(`tru`)}},
	}
}

// Two requests have the same receipt when, and only when, they have the same encoding.
func TestInspectionFingerprintSameForTheSameEncoding(t *testing.T) {
	s := supportedInspection()
	requests := map[string]*ChatCompletionRequest{}
	for name, body := range encodeCases {
		requests[name] = decodeCase(t, body)
	}
	message := func(m Message) *ChatCompletionRequest {
		return &ChatCompletionRequest{Model: "m", Messages: []Message{m}}
	}
	requests["plain, with spaces"] = message(Message{Role: "user", Content: json.RawMessage(` "hi" `)})
	requests["html characters, escaped"] = &ChatCompletionRequest{Model: "a<b>&c", Messages: []Message{{Role: "user", Content: json.RawMessage(`"\u003cb\u003e\u0026amp;\u003c/b\u003e"`)}}}
	requests["another role"] = message(Message{Role: "system", Content: json.RawMessage(`"hi"`)})
	requests["a name"] = message(Message{Role: "user", Name: "n", Content: json.RawMessage(`"hi"`)})
	requests["a limit"] = message(Message{Role: "user", Content: json.RawMessage(`"hi"`)})
	limit := 5
	requests["a limit"].MaxTokens = &limit
	for name, extra := range map[string]map[string]json.RawMessage{
		"an unknown field": {"x": json.RawMessage(`1`)},
		"extra messages":   {"x": json.RawMessage(`1`), "messages": json.RawMessage(`[]`)}, // sent in place of the messages
	} {
		requests[name] = message(Message{Role: "user", Content: json.RawMessage(`"hi"`)})
		requests[name].Extra = extra
	}

	type print struct {
		encoding string
		digest   [sha256.Size]byte
	}
	prints := map[string]print{}
	for name, req := range requests {
		encoding, err := json.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		digest, ok := s.fingerprint(InspectionInput, req)
		if !ok {
			t.Fatalf("%s: no fingerprint", name)
		}
		prints[name] = print{string(encoding), digest}
	}
	same := 0
	for a, pa := range prints {
		for b, pb := range prints {
			if (pa.encoding == pb.encoding) != (pa.digest == pb.digest) {
				t.Errorf("%q and %q: same encoding %v, same fingerprint %v", a, b, pa.encoding == pb.encoding, pa.digest == pb.digest)
			}
			if a != b && pa.encoding == pb.encoding {
				same++
			}
		}
	}
	if same == 0 {
		t.Error("no two requests have the same encoding")
	}

	for name, req := range invalidRequests() {
		if _, ok := s.fingerprint(InspectionInput, req); ok {
			t.Errorf("%s has a fingerprint", name)
		}
	}
}

// Content that is encoded again between two comparisons is still the inspected one.
func TestInspectionDecisionStandsForTheSameContent(t *testing.T) {
	const inspected = `[{"type":"text","text":"a <b> & c"}]`
	for name, c := range map[string]struct {
		content string
		stands  bool
	}{
		"the same bytes": {inspected, true},
		"spaces":         {` [ { "type" : "text" , "text" : "a <b> & c" } ] `, true},
		"escaped":        {`[{"type":"text","text":"a \u003cb\u003e \u0026 c"}]`, true},
		"a space inside": {`[{"type":"text","text":"a  <b> & c"}]`, false},
		"another text":   {`[{"type":"text","text":"a <i> & c"}]`, false},
	} {
		t.Run(name, func(t *testing.T) {
			request := func(content string) *ChatCompletionRequest {
				return &ChatCompletionRequest{Model: "m", Messages: []Message{{Role: "user", Content: json.RawMessage(content)}}}
			}
			s := supportedInspection()
			s.BindPrincipal("org", "key")
			s.Complete(InspectionInput, request(inspected))
			s.Decide(InspectionInput, request(inspected))
			if got := s.IsDecided(InspectionInput, request(c.content)); got != c.stands {
				t.Errorf("decided = %v, want %v", got, c.stands)
			}
		})
	}
}

func TestLargeRequestIsHashedWithOneEncoding(t *testing.T) {
	const size = 1 << 20
	req := &ChatCompletionRequest{Model: "m", Messages: []Message{
		{Role: "system", Content: json.RawMessage(`"be brief"`)},
		{Role: "user", Content: json.RawMessage(`"` + strings.Repeat("a", size) + `"`)},
	}}
	s := supportedInspection()
	// One buffer, and one more with -race. A second encoding is two more.
	if got := allocated.PerByte(size, func() { s.fingerprint(InspectionInput, req) }); got > 2.5 {
		t.Errorf("%.2f bytes allocated for each byte of the request, want at most 2.5", got)
	}
}
