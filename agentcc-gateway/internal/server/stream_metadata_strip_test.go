package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// Spellings of agentcc_metadata an upstream can use for a key of its own. The
// escaped ones are put together from parts so that no step that reads escapes
// can turn them into the plain spelling.
const (
	escapedMetadataKey      = "agentcc" + "\\" + "u005fmetadata"
	escapedUpperHexKey      = "agentcc" + "\\" + "u005Fmetadata"
	escapedFirstLetterKey   = "\\" + "u0061gentcc_metadata"
	upstreamMetadataPayload = `{"guardrail_misconfigured":7}`
)

// upstreamKeySpellings are the spellings the fixtures below use besides the
// gateway's own; none may reach a client.
var upstreamKeySpellings = []string{"Agentcc_Metadata", "AGENTCC_METADATA", "AgentCC_metadata", escapedMetadataKey}

// idLines are an event's id: and retry: fields, which a rewritten event keeps.
const idLines = "id: synthetic-7\nretry: 5000\n"

// doneNamingTheKey is a run stream's [DONE] whose comment and id: name the
// key. Only data is JSON a client reads, so the event is relayed as it is.
const doneNamingTheKey = "event: done\n: no agentcc_metadata here\nid: agentcc_metadata-8\ndata: [DONE]\n\n"

// Events of the native streams that carry no agentcc_metadata: the relay sends
// each byte for byte.
const (
	unchangedDelta          = "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello there\"}}\n\n"
	unchangedResponsesDelta = "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"sequence_number\":1,\"delta\":\"hi\"}\n\n"
	unchangedGenAIChunk     = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"lo\"}]}}]}\n\n"
	unchangedAssistantDelta = "event: thread.message.delta\ndata: {\"id\":\"msg_1\",\"object\":\"thread.message.delta\",\"delta\":{\"content\":[{\"index\":0,\"type\":\"text\",\"text\":{\"value\":\"hi\"}}]}}\n\n"
)

// upstreamMetadataReply is what the test upstream answers on one route: a
// stream, a whole JSON body, or both.
type upstreamMetadataReply struct {
	stream, body string
}

// upstreamMetadataReplies are native replies whose upstream puts an
// agentcc_metadata of its own, with a guardrail_misconfigured count, on its
// events and bodies: in another case, written with an escape, as the gateway
// spells it, inside a Responses event's response object, nested deeper (an
// Anthropic message, the items of a list), and in events the gateway cannot
// read as JSON. The GenAI stream starts with a byte order mark. The run
// stream ends with a [DONE] whose comment and id: name the key, which is not
// JSON a client reads. Keyed by the suffix of the upstream path.
var upstreamMetadataReplies = map[string]upstreamMetadataReply{
	"/messages": {
		stream: "event: message_start\n" + idLines + "data: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1},\"AGENTCC_METADATA\":" + upstreamMetadataPayload + "},\"Agentcc_Metadata\":" + upstreamMetadataPayload + "}\n\n" +
			"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n" +
			unchangedDelta +
			"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n" +
			"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2},\"" + escapedMetadataKey + "\":" + upstreamMetadataPayload + "}\n\n" +
			"event: message_stop\ndata: {\"type\":\"message_stop\",\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n",
		body: "{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[{\"type\":\"text\",\"text\":\"hi\"}],\"stop_reason\":\"end_turn\",\"usage\":{\"input_tokens\":5,\"output_tokens\":1},\"Agentcc_Metadata\":" + upstreamMetadataPayload + "}",
	},
	"/responses": {
		stream: "event: response.created\n" + idLines + "data: {\"type\":\"response.created\",\"sequence_number\":0,\"response\":{\"id\":\"resp_1\",\"status\":\"in_progress\",\"model\":\"gpt-4o\",\"agentcc_metadata\":" + upstreamMetadataPayload + "},\"AGENTCC_METADATA\":" + upstreamMetadataPayload + "}\n\n" +
			unchangedResponsesDelta +
			"event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":2,\"response\":{\"id\":\"resp_1\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"usage\":{\"input_tokens\":11,\"output_tokens\":7,\"total_tokens\":18},\"Agentcc_Metadata\":" + upstreamMetadataPayload + "},\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n",
		body: "{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"output\":[{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hi\"}]}],\"usage\":{\"input_tokens\":5,\"output_tokens\":1,\"total_tokens\":6},\"" + escapedMetadataKey + "\":" + upstreamMetadataPayload + "}",
	},
	":streamGenerateContent": {
		stream: "\xEF\xBB\xBF" + "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hel\"}]}}],\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n" +
			unchangedGenAIChunk +
			idLines + "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"!\"}]}}],\"" + escapedMetadataKey + "\":" + upstreamMetadataPayload + "}\n\n" +
			"data: {\"candidates\":[],\"agentcc_metadata\":" + upstreamMetadataPayload + "}{\"synthetic-marker\":1}\n\n" +
			"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":5,\"candidatesTokenCount\":3,\"totalTokenCount\":8}}\n\n",
	},
	":generateContent": {
		body: "{\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":5,\"candidatesTokenCount\":1,\"totalTokenCount\":6},\"AGENTCC_METADATA\":" + upstreamMetadataPayload + "}",
	},
	"/runs": {
		stream: "event: thread.run.created\n" + idLines + "data: {\"id\":\"run_1\",\"object\":\"thread.run\",\"status\":\"queued\",\"model\":\"gpt-4o\",\"usage\":null,\"AgentCC_metadata\":" + upstreamMetadataPayload + "}\n\n" +
			unchangedAssistantDelta +
			"event: thread.message.delta\ndata: {\"object\":\"thread.message.delta\",\"delta\":NaN,\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n" +
			"event: thread.run.completed\ndata: {\"id\":\"run_1\",\"object\":\"thread.run\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5,\"total_tokens\":15},\"" + escapedMetadataKey + "\":" + upstreamMetadataPayload + "}\n\n" +
			doneNamingTheKey,
		body: "{\"id\":\"run_1\",\"object\":\"thread.run\",\"status\":\"queued\",\"model\":\"gpt-4o\",\"usage\":null,\"tools\":[{\"type\":\"code_interpreter\",\"AGENTCC_METADATA\":" + upstreamMetadataPayload + "}],\"AgentCC_metadata\":" + upstreamMetadataPayload + "}",
	},
}

// upstreamMetadataServer serves upstreamMetadataReplies: the stream when the
// request asks for one, the body otherwise.
func upstreamMetadataServer(t *testing.T) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		stream := strings.Contains(string(body), `"stream":true`) || strings.HasSuffix(r.URL.Path, ":streamGenerateContent")
		for suffix, reply := range upstreamMetadataReplies {
			if !strings.HasSuffix(r.URL.Path, suffix) {
				continue
			}
			if stream {
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(http.StatusOK)
				io.WriteString(w, reply.stream)
				w.(http.Flusher).Flush()
				time.Sleep(20 * time.Millisecond)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, reply.body)
			return
		}
		io.WriteString(w, `{"data":[]}`) // the startup connectivity check
	}))
	t.Cleanup(ts.Close)
	return ts
}

// assistantsRunRoute starts an Assistants run on its own stream.
var assistantsRunRoute = streamRoute{"assistants run", "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1","stream":true}`}

// relayedStreamKeeps are the bytes each relayed stream must still hold: the
// events that carry no such key, byte for byte; the id: and retry: lines of a
// rewritten event, still ahead of its data; the terminal event.
var relayedStreamKeeps = map[string][]string{
	nativeRoute.name:        {unchangedDelta, "event: message_start\n" + idLines + "data: {", "event: message_stop\n"},
	responsesRoute.name:     {unchangedResponsesDelta, "event: response.created\n" + idLines + "data: {", "event: response.completed\n"},
	genaiNativeRoute.name:   {unchangedGenAIChunk, idLines + "data: {", `"finishReason":"STOP"`},
	assistantsRunRoute.name: {unchangedAssistantDelta, "event: thread.run.created\n" + idLines + "data: {", "event: thread.run.completed\n", doneNamingTheKey},
}

// assertNoUpstreamMetadata fails when body holds any spelling of the
// upstream's agentcc_metadata, its count, or an event the gateway could not
// read as JSON.
func assertNoUpstreamMetadata(t *testing.T, body string) {
	t.Helper()
	if strings.Contains(strings.ToLower(body), "guardrail_misconfigured") {
		t.Fatalf("relayed reply carries the upstream's count:\n%s", body)
	}
	for _, spelling := range upstreamKeySpellings {
		if strings.Contains(body, spelling) {
			t.Fatalf("relayed reply carries the upstream's key spelled %s:\n%s", spelling, body)
		}
	}
	if strings.Contains(body, "NaN") || strings.Contains(body, "synthetic-marker") {
		t.Fatalf("relayed stream carries an event that is not readable JSON:\n%s", body)
	}
}

// metadataKeys reads payload as a JSON object and returns the values of its
// keys that read as agentcc_metadata, at the top level and in its response
// object. It returns nothing for a payload that is not an object.
func metadataKeys(t *testing.T, payload string) (top map[string]json.RawMessage, nested int) {
	t.Helper()
	var fields map[string]json.RawMessage
	if json.Unmarshal([]byte(payload), &fields) != nil {
		return nil, 0
	}
	top = map[string]json.RawMessage{}
	for k, v := range fields {
		if strings.EqualFold(k, streamMetadataKey) {
			top[k] = v
		}
		if strings.EqualFold(k, "response") {
			var inner map[string]json.RawMessage
			_ = json.Unmarshal(v, &inner)
			for ik := range inner {
				if strings.EqualFold(ik, streamMetadataKey) {
					nested++
				}
			}
		}
	}
	return top, nested
}

// ownMetadataEvents counts the events of body that carry the gateway's own
// agentcc_metadata, its cost in it, and fails on any other key that reads as
// agentcc_metadata, at the top level or in a response object.
func ownMetadataEvents(t *testing.T, body string) int {
	t.Helper()
	own := 0
	for _, frame := range sseFrames(body) {
		top, nested := metadataKeys(t, frame.data)
		if nested != 0 {
			t.Fatalf("event %q carries the upstream's key in its response object:\n%s", frame.event, frame.data)
		}
		for k, v := range top {
			var meta map[string]json.RawMessage
			_ = json.Unmarshal(v, &meta)
			if _, hasCost := meta["cost"]; k != streamMetadataKey || !hasCost {
				t.Fatalf("event %q carries a key %q that is not the gateway's:\n%s", frame.event, k, frame.data)
			}
			own++
		}
	}
	return own
}

// A relayed native stream (Anthropic messages, Responses, GenAI, an Assistants
// run) never carries an agentcc_metadata the upstream wrote, in any case or
// spelling, on any event or inside a Responses event's response object, with
// or without x-agentcc-include-metadata. Events that carry none are relayed
// byte for byte; a rewritten event keeps its id: and retry: lines; an event
// that names the key in data that is not readable JSON is not relayed; a
// byte order mark ahead of the first event does not hide that event's key.
// The gateway's own metadata goes on one event when asked for (the
// Assistants relay adds none).
func TestRelayedStreamDropsUpstreamMetadata(t *testing.T) {
	upstream := upstreamMetadataServer(t)
	gateway := streamingGateway(t, upstream.URL)
	for _, route := range []streamRoute{nativeRoute, responsesRoute, genaiNativeRoute, assistantsRunRoute} {
		for _, include := range []bool{false, true} {
			name := route.name + "/without metadata header"
			headers := map[string]string{"Authorization": "Bearer synthetic-key"}
			if include {
				name = route.name + "/with metadata header"
				headers["x-agentcc-include-metadata"] = "true"
			}
			t.Run(name, func(t *testing.T) {
				resp, body := postStream(t, gateway, route, headers)
				if resp.StatusCode != http.StatusOK {
					t.Fatalf("status %d: %s", resp.StatusCode, body)
				}
				assertNoUpstreamMetadata(t, body)
				wantOwn := 0
				if include && route != assistantsRunRoute {
					wantOwn = 1
				}
				if own := ownMetadataEvents(t, body); own != wantOwn {
					t.Fatalf("the gateway's own metadata is on %d events, want %d:\n%s", own, wantOwn, body)
				}
				for _, kept := range relayedStreamKeeps[route.name] {
					if !strings.Contains(body, kept) {
						t.Fatalf("relayed stream lost %q:\n%s", kept, body)
					}
				}
			})
		}
	}
}

// nonStreamMetadataRoutes ask the same upstreams for a whole response, and
// name a field each reply must keep.
var nonStreamMetadataRoutes = []struct {
	route streamRoute
	keep  string
}{
	{streamRoute{"messages native", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}`}, `"id":"msg_1"`},
	{streamRoute{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`}, `"id":"resp_1"`},
	{streamRoute{"genai native", "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}, `"candidates"`},
	{streamRoute{"assistants run", "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1"}`}, `"id":"run_1"`},
}

// A whole relayed response (Anthropic messages, Responses, GenAI, Assistants)
// never carries an agentcc_metadata the upstream wrote, in any case or
// spelling; the rest of the response is kept.
func TestRelayedResponseDropsUpstreamMetadata(t *testing.T) {
	upstream := upstreamMetadataServer(t)
	gateway := streamingGateway(t, upstream.URL)
	for _, tc := range nonStreamMetadataRoutes {
		t.Run(tc.route.name, func(t *testing.T) {
			resp, body := postStream(t, gateway, tc.route, map[string]string{"Authorization": "Bearer synthetic-key"})
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status %d: %s", resp.StatusCode, body)
			}
			assertNoUpstreamMetadata(t, body)
			if top, _ := metadataKeys(t, body); top == nil || len(top) != 0 {
				t.Fatalf("reply is not an object without agentcc_metadata:\n%s", body)
			}
			if !strings.Contains(body, tc.keep) {
				t.Fatalf("reply lost %s:\n%s", tc.keep, body)
			}
		})
	}
}

// A stored Responses response is read back without the upstream's
// agentcc_metadata: one stored by a create now, and one stored before the key
// was dropped on the way in.
func TestStoredResponseDropsUpstreamMetadata(t *testing.T) {
	upstream := upstreamMetadataServer(t)
	srv := streamingServer(t, upstream.URL)
	gateway := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gateway.Close)
	srv.handlers.responsesStore.Put("resp_stored", "", []byte(`{"id":"resp_stored","object":"response","output":[],"AgentCC_metadata":`+upstreamMetadataPayload+`}`))
	if resp, body := postStream(t, gateway.URL, nonStreamMetadataRoutes[1].route, nil); resp.StatusCode != http.StatusOK {
		t.Fatalf("create: status %d: %s", resp.StatusCode, body)
	}
	// The create stored the response already cleaned: read from the store
	// itself, not through GET, which cleans again on the way out.
	stored := srv.handlers.responsesStore.Get("resp_1", "")
	if stored == nil {
		t.Fatal("the create stored nothing")
	}
	assertNoUpstreamMetadata(t, string(stored.Body))
	if top, _ := metadataKeys(t, string(stored.Body)); top == nil || len(top) != 0 {
		t.Fatalf("stored body is not an object without agentcc_metadata:\n%s", stored.Body)
	}
	for _, id := range []string{"resp_1", "resp_stored"} {
		t.Run(id, func(t *testing.T) {
			resp, err := http.Get(gateway.URL + "/v1/responses/" + id)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			raw, err := io.ReadAll(resp.Body)
			if err != nil {
				t.Fatal(err)
			}
			body := string(raw)
			if resp.StatusCode != http.StatusOK || !strings.Contains(body, `"id":"`+id+`"`) {
				t.Fatalf("status %d, want the stored response: %s", resp.StatusCode, body)
			}
			assertNoUpstreamMetadata(t, body)
			if top, _ := metadataKeys(t, body); len(top) != 0 {
				t.Fatalf("stored response carries agentcc_metadata:\n%s", body)
			}
		})
	}
}

// withoutUpstreamMetadata on one event at a time: every spelling of the key
// is removed at any depth, and only the data: field is rewritten, its other
// bytes in order; an event whose data does not name the key keeps its bytes,
// whatever its comment or id: says; an event that names the key in data that
// is not readable JSON loses its data and keeps its other lines.
func TestWithoutUpstreamMetadata(t *testing.T) {
	for _, tc := range []struct {
		name, raw, want string
		dropped         bool
	}{
		{"no key", unchangedDelta, unchangedDelta, false},
		{"escape that spells no key", "data: {\"text\":\"caf\\u00e9\"}\n\n", "data: {\"text\":\"caf\\u00e9\"}\n\n", false},
		{"key letters in content only", "data: {\"delta\":{\"text\":\"agentcc_metadata\"}}\n\n", "data: {\"delta\":{\"text\":\"agentcc_metadata\"}}\n\n", false},
		{"not an object", "data: \"agentcc_metadata\"\n\n", "data: \"agentcc_metadata\"\n\n", false},
		{"done", "data: [DONE]\n\n", "data: [DONE]\n\n", false},
		{"unreadable without the key", "data: {\"delta\":NaN}\n\n", "data: {\"delta\":NaN}\n\n", false},
		// Only data is JSON a client reads: a comment or id: that names the
		// key never costs a [DONE] or a frame with no data its bytes.
		{"done behind a comment naming the key", "event: done\n: agentcc_metadata\ndata: [DONE]\n\n", "event: done\n: agentcc_metadata\ndata: [DONE]\n\n", false},
		{"done with an id naming the key", "id: agentcc_metadata\ndata: [DONE]\n\n", "id: agentcc_metadata\ndata: [DONE]\n\n", false},
		{"control frame naming the key", ": agentcc_metadata\nretry: 3000\n\n", ": agentcc_metadata\nretry: 3000\n\n", false},
		{"readable data, comment naming the key", ": AGENTCC_METADATA\ndata: {\"a\":1}\n\n", ": AGENTCC_METADATA\ndata: {\"a\":1}\n\n", false},
		{
			"key, other fields kept",
			"event: message_delta\n: note\n" + idLines + "data: {\"type\":\"message_delta\",\"agentcc_metadata\":" + upstreamMetadataPayload + ",\"usage\":{\"output_tokens\":2}}\n\n",
			"event: message_delta\n: note\n" + idLines + "data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":2}}\n\n",
			false,
		},
		{"key in mixed case", "data: {\"Agentcc_Metadata\":" + upstreamMetadataPayload + ",\"a\":1}\n\n", "data: {\"a\":1}\n\n", false},
		{"key in upper case", "data: {\"AGENTCC_METADATA\":" + upstreamMetadataPayload + ",\"a\":1}\n\n", "data: {\"a\":1}\n\n", false},
		{"escaped key", "data: {\"a\":1,\"" + escapedMetadataKey + "\":" + upstreamMetadataPayload + "}\n\n", "data: {\"a\":1}\n\n", false},
		{"escaped key, upper-case hex", "data: {\"a\":1,\"" + escapedUpperHexKey + "\":" + upstreamMetadataPayload + "}\n\n", "data: {\"a\":1}\n\n", false},
		{"escaped first letter", "data: {\"a\":1,\"" + escapedFirstLetterKey + "\":" + upstreamMetadataPayload + "}\n\n", "data: {\"a\":1}\n\n", false},
		{"key twice", "data: {\"agentcc_metadata\":1,\"a\":1,\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n", "data: {\"a\":1}\n\n", false},
		{
			"key in the response object",
			"event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"Agentcc_Metadata\":" + upstreamMetadataPayload + ",\"status\":\"completed\"}}\n\n",
			"event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"status\":\"completed\"}}\n\n",
			false,
		},
		{
			"response twice, the key in the first",
			"data: {\"response\":{\"agentcc_metadata\":" + upstreamMetadataPayload + ",\"id\":\"a\"},\"response\":{\"id\":\"b\"}}\n\n",
			"data: {\"response\":{\"id\":\"a\"},\"response\":{\"id\":\"b\"}}\n\n",
			false,
		},
		{
			"key in a nested message",
			"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"usage\":{\"input_tokens\":5,\"AGENTCC_METADATA\":1},\"agentcc_metadata\":" + upstreamMetadataPayload + "}}\n\n",
			"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"usage\":{\"input_tokens\":5}}}\n\n",
			false,
		},
		{
			"key in list items",
			"data: {\"object\":\"list\",\"data\":[{\"id\":\"run_1\",\"Agentcc_Metadata\":" + upstreamMetadataPayload + "},{\"id\":\"run_2\"}]}\n\n",
			"data: {\"object\":\"list\",\"data\":[{\"id\":\"run_1\"},{\"id\":\"run_2\"}]}\n\n",
			false,
		},
		{"markup kept", "data: {\"agentcc_metadata\":1,\"text\":\"<b>&</b>\"}\n\n", "data: {\"text\":\"<b>&</b>\"}\n\n", false},
		{"CRLF", "event: x\r\ndata: {\"agentcc_metadata\":1,\"b\":2}\r\n\r\n", "event: x\ndata: {\"b\":2}\n\n", false},
		{"data on two lines", "data: {\"agentcc_metadata\":1,\ndata: \"b\":2}\n\n", "data: {\"b\":2}\n\n", false},
		{"NaN payload", "event: message_delta\n" + idLines + "data: {\"delta\":NaN,\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n", "event: message_delta\n" + idLines + "\n", true},
		{"two objects on one line", "data: {\"a\":1}{\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n", "", true},
		{"two objects on two lines", "data: {\"a\":1}\ndata: {\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n", "", true},
		{"escaped key in unreadable data", "data: {\"" + escapedMetadataKey + "\":" + upstreamMetadataPayload + ",\"x\":Infinity}\n\n", "", true},
		{"byte order mark ahead of the event", "\xEF\xBB\xBF" + "data: {\"agentcc_metadata\":" + upstreamMetadataPayload + ",\"a\":1}\n\n", "data: {\"a\":1}\n\n", false},
		// Two marks: a relay that dropped one would read no data field and
		// send the event on, and a client that drops the other would read it.
		{"two byte order marks ahead of the event", "\xEF\xBB\xBF\xEF\xBB\xBF" + "data: {\"agentcc_metadata\":" + upstreamMetadataPayload + ",\"a\":1}\n\n", "data: {\"a\":1}\n\n", false},
		// A "data" line with no colon is a data field (an empty value): it
		// goes with the other data lines, never stays behind on its own to
		// be dispatched as an empty event.
		{"bare data line, readable data", "data\ndata: {\"agentcc_metadata\":" + upstreamMetadataPayload + ",\"a\":1}\n\n", "data: {\"a\":1}\n\n", false},
		{"bare data line, unreadable data", "event: message_delta\ndata\ndata: {\"delta\":NaN,\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n", "event: message_delta\n\n", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// Read as a relay reads it, from the start of a stream.
			ev, err := streaming.NewEventReader(strings.NewReader(tc.raw)).Next()
			if err != nil && err != io.EOF {
				t.Fatal(err)
			}
			got, dropped := withoutUpstreamMetadata(ev)
			if got.Name != ev.Name {
				t.Fatalf("name = %q, want %q", got.Name, ev.Name)
			}
			if dropped != tc.dropped {
				t.Fatalf("dropped = %v, want %v", dropped, tc.dropped)
			}
			if string(got.Raw) != tc.want {
				t.Fatalf("got  %q\nwant %q", got.Raw, tc.want)
			}
			if !tc.dropped && tc.want == tc.raw && &got.Raw[0] != &ev.Raw[0] {
				t.Fatal("an event with nothing to remove was copied, want it as it arrived")
			}
		})
	}
}

// withoutUpstreamMetadataBody hands back the very body it was given when
// there is nothing to remove, removes every spelling at any depth otherwise,
// and refuses a body that names the key but is not readable JSON.
func TestWithoutUpstreamMetadataBody(t *testing.T) {
	for _, body := range []string{`{"id":"r","text":"agentcc_metadata"}`, `not json`, `{"id":"r","x":NaN}`, "\xEF\xBB\xBF{\"id\":\"r\"}"} {
		in := []byte(body)
		out, apiErr := withoutUpstreamMetadataBody(in)
		if apiErr != nil || &out[0] != &in[0] || string(out) != body {
			t.Fatalf("%q: got %s (%v), want the same body", body, out, apiErr)
		}
	}
	for _, tc := range []struct{ in, want string }{
		{`{"id":"r","response":{"` + escapedMetadataKey + `":1,"id":"n"},"AGENTCC_METADATA":` + upstreamMetadataPayload + `}`, `{"id":"r","response":{"id":"n"}}`},
		// Every occurrence of a duplicated member is cleaned, not only the
		// last one a map decoder keeps.
		{`{"response":{"agentcc_metadata":1,"id":"a"},"response":{"id":"b"}}`, `{"response":{"id":"a"},"response":{"id":"b"}}`},
		{`{"data":[{"id":"a","Agentcc_Metadata":` + upstreamMetadataPayload + `}],"object":"list"}`, `{"data":[{"id":"a"}],"object":"list"}`},
	} {
		out, apiErr := withoutUpstreamMetadataBody([]byte(tc.in))
		if apiErr != nil || string(out) != tc.want {
			t.Fatalf("%s: got %s (%v), want %s", tc.in, out, apiErr, tc.want)
		}
	}
	// A JSON body that names the key but is not readable (a byte order mark
	// ahead of it, a NaN, cut short) is not relayed: a lenient client could
	// read the key in it.
	for _, body := range []string{
		"\xEF\xBB\xBF{\"agentcc_metadata\":" + upstreamMetadataPayload + "}",
		`{"x":NaN,"agentcc_metadata":` + upstreamMetadataPayload + `}`,
		`{"id":"r","agentcc_metadata":` + upstreamMetadataPayload,
		// UTF-16 and UTF-32 JSON: the key's letters are not contiguous ASCII
		// bytes, so a scan for them finds none, but a client that decodes
		// the encoding reads them. Such a body is not readable to the
		// gateway, whether it names the key or not.
		string(utf16LE(string(rune(0xFEFF)) + "{\"agentcc_metadata\":" + upstreamMetadataPayload + "}")),
		string(utf16LE("{\"agentcc_metadata\":" + upstreamMetadataPayload + "}")),
		string(utf16BE(string(rune(0xFEFF)) + "{\"input_tokens\":5}")),
		string(utf16LE("{\"input_tokens\":5}")),
		"{\"input_tokens\":5}\x00",
	} {
		out, apiErr := withoutUpstreamMetadataBody([]byte(body))
		if apiErr == nil || out != nil {
			t.Fatalf("%q: got %s, want it refused", body, out)
		}
		if apiErr.Status != http.StatusBadGateway || strings.Contains(apiErr.Message, "guardrail_misconfigured") {
			t.Fatalf("%q: refused with %+v, want a 502 that quotes nothing of the body", body, apiErr)
		}
	}
}

// withStreamMetadata rewrites only the terminal event's data: line; its
// event:, id: and retry: lines stay, in order, ahead of the data.
func TestWithStreamMetadataKeepsControlLines(t *testing.T) {
	ev, err := streaming.NewEventReader(strings.NewReader("event: message_stop\n" + idLines + "data: {\"type\":\"message_stop\"}\n\n")).Next()
	if err != nil {
		t.Fatal(err)
	}
	got := string(withStreamMetadata(ev, &models.AgentccStreamMetadata{Cost: 0.5, LatencyMs: 3}))
	want := "event: message_stop\n" + idLines + "data: {\"type\":\"message_stop\",\"agentcc_metadata\":{\"cost\":0.5,\"latency_ms\":3}}\n\n"
	if got != want {
		t.Fatalf("got  %q\nwant %q", got, want)
	}
}
