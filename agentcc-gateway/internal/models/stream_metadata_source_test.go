package models

import (
	"encoding/json"
	"strings"
	"testing"
)

// An upstream chunk cannot supply any of the gateway's agentcc_metadata: the
// whole object is dropped when the chunk is decoded, a cost in it included, so
// a relayed chunk never carries one and a client that adds up the chunks'
// costs never counts it. The gateway's own chunks, built in code, keep theirs.
func TestStreamChunkDropsUpstreamMetadata(t *testing.T) {
	for _, tc := range []struct{ name, upstream string }{
		{"count only", `{"id":"c","choices":[],"agentcc_metadata":{"guardrail_misconfigured":3}}`},
		{"cost only", `{"id":"c","choices":[],"agentcc_metadata":{"cost":1.5}}`},
		{"count with cost", `{"id":"c","choices":[],"agentcc_metadata":{"cost":1.5,"latency_ms":7,"guardrail_misconfigured":3}}`},
		// A key in another case is the same key to a decoder that ignores
		// case; it is dropped too.
		{"key in another case", `{"id":"c","choices":[],"Agentcc_Metadata":{"cost":1.5}}`},
		{"key and field in upper case", `{"id":"c","choices":[],"AGENTCC_METADATA":{"COST":1.5}}`},
		{"escaped key", `{"id":"c","choices":[],"agentcc` + "\\" + `u005fmetadata":{"cost":1.5}}`},
		{"both spellings", `{"id":"c","choices":[],"agentcc_metadata":{"cost":1.5},"AgentCC_metadata":{"guardrail_misconfigured":3}}`},
		// At any depth: in the usage block and in a provider's own field.
		{"in usage", `{"id":"c","choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2,"agentcc_metadata":{"cost":1.5}}}`},
		{"in a provider's own field", `{"id":"c","choices":[],"citations":[{"url":"u","agentcc_metadata":{"cost":1.5}}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var chunk StreamChunk
			if err := json.Unmarshal([]byte(tc.upstream), &chunk); err != nil {
				t.Fatal(err)
			}
			if chunk.AgentccMetadata != nil {
				t.Fatalf("decoded chunk kept the upstream's metadata: %+v", *chunk.AgentccMetadata)
			}
			out, err := json.Marshal(chunk)
			if err != nil {
				t.Fatal(err)
			}
			for _, forged := range []string{"agentcc_metadata", "agentcc\\u005fmetadata", "guardrail_misconfigured", `"cost"`} {
				if strings.Contains(strings.ToLower(string(out)), forged) {
					t.Fatalf("relayed chunk carries the upstream's %s: %s", forged, out)
				}
			}
			if !strings.Contains(string(out), `"id":"c"`) {
				t.Fatalf("relayed chunk lost its id: %s", out)
			}
		})
	}

	own := StreamChunk{AgentccMetadata: &AgentccStreamMetadata{Cost: 0.25, GuardrailMisconfigured: 2}}
	out, err := json.Marshal(own)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(out), `"guardrail_misconfigured":2`) || !strings.Contains(string(out), `"cost":0.25`) {
		t.Fatalf("the gateway's own chunk lost its metadata: %s", out)
	}
}

// A whole chat response from upstream cannot carry an agentcc_metadata either,
// in any case or at any depth: the key is dropped when the response is
// decoded, and the provider's other additions are kept.
func TestChatResponseDropsUpstreamMetadata(t *testing.T) {
	for _, key := range []string{"agentcc_metadata", "Agentcc_Metadata", "AGENTCC_METADATA"} {
		t.Run(key, func(t *testing.T) {
			upstream := `{"id":"c","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":[{"type":"text","text":"hi","` + key + `":{"cost":2}}]},"finish_reason":"stop"}],` +
				`"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2,"` + key + `":{"cost":2}},` +
				`"citations":["synthetic"],"` + key + `":{"guardrail_misconfigured":3}}`
			var resp ChatCompletionResponse
			if err := json.Unmarshal([]byte(upstream), &resp); err != nil {
				t.Fatal(err)
			}
			out, err := json.Marshal(resp)
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(strings.ToLower(string(out)), "agentcc_metadata") {
				t.Fatalf("relayed response carries the upstream's key: %s", out)
			}
			if !strings.Contains(string(out), `"citations":["synthetic"]`) || !strings.Contains(string(out), `"text":"hi"`) {
				t.Fatalf("relayed response lost the provider's own fields: %s", out)
			}
		})
	}
}

// StripReservedKeys removes every member named agentcc_metadata, in any case
// or escape and at any depth, and keeps every other byte in place; with
// nothing to remove it hands back the very payload it was given.
func TestStripReservedKeys(t *testing.T) {
	const escaped = "agentcc" + "\\" + "u005Fmetadata"
	for _, tc := range []struct{ name, in, want string }{
		{"only member", `{"agentcc_metadata":{"cost":1}}`, `{}`},
		{"first member", `{"agentcc_metadata":1,"a":2}`, `{"a":2}`},
		{"last member", `{"a":2,"agentcc_metadata":1}`, `{"a":2}`},
		{"middle member", `{"a":1,"agentcc_metadata":[1,{"b":2}],"c":3}`, `{"a":1,"c":3}`},
		{"twice", `{"agentcc_metadata":1,"a":2,"AGENTCC_METADATA":3}`, `{"a":2}`},
		{"escaped", `{"a":1,"` + escaped + `":2}`, `{"a":1}`},
		{"nested object", `{"message":{"id":"m","Agentcc_Metadata":{"cost":9}},"type":"x"}`, `{"message":{"id":"m"},"type":"x"}`},
		{"array items", `{"data":[{"id":"r1","agentcc_metadata":1},{"id":"r2"},3,"s"]}`, `{"data":[{"id":"r1"},{"id":"r2"},3,"s"]}`},
		{"top-level array", `[{"agentcc_metadata":1},[{"agentcc_metadata":2}]]`, `[{},[{}]]`},
		{"duplicate response members", `{"response":{"agentcc_metadata":1,"id":"a"},"response":{"id":"b"}}`, `{"response":{"id":"a"},"response":{"id":"b"}}`},
		{"whitespace kept", "{ \"a\" : 1 ,\n \"agentcc_metadata\" : 2 }", "{ \"a\" : 1 }"},
		{"strings with braces and quotes", `{"t":"{\"agentcc_metadata\":1}]","agentcc_metadata":2}`, `{"t":"{\"agentcc_metadata\":1}]"}`},
		{"empty containers", `{"a":{},"b":[],"agentcc_metadata":null}`, `{"a":{},"b":[]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			out, changed, readable := StripReservedKeys([]byte(tc.in))
			if !readable || !changed || string(out) != tc.want {
				t.Fatalf("got %s changed=%v readable=%v, want %s", out, changed, readable, tc.want)
			}
		})
	}
	for _, unchanged := range []string{
		`{"a":"agentcc_metadata"}`, `"agentcc_metadata"`, `12`, `null`, ` {"a":[1,2,{"b":true}]} `, `[]`,
	} {
		in := []byte(unchanged)
		out, changed, readable := StripReservedKeys(in)
		if !readable || changed || len(out) != len(in) || &out[0] != &in[0] {
			t.Fatalf("%s: got %s changed=%v readable=%v, want the same payload", unchanged, out, changed, readable)
		}
	}
	for _, unreadable := range []string{`{"agentcc_metadata":NaN}`, "\xEF\xBB\xBF{\"agentcc_metadata\":1}", `{"agentcc_metadata":1`, `{"a":1}{"agentcc_metadata":1}`, ``} {
		if _, changed, readable := StripReservedKeys([]byte(unreadable)); readable || changed {
			t.Fatalf("%q: changed=%v readable=%v, want unreadable", unreadable, changed, readable)
		}
	}
}

// A tool call's input is the model's output: a native relay keeps a member
// named agentcc_metadata inside it byte for byte (an Anthropic tool_use
// input, streamed or whole, a GenAI functionCall's args, an OpenAI function
// call's arguments written as an object, a Responses function_call item's
// arguments), while the same key anywhere else is removed: at the top level,
// in a message, in metadata and in usage objects, including a usage object
// that claims a tool type, an object that only looks like a tool call, an
// object whose "type" is written again with any value, a tool definition's
// schema example, a function call outside a tool_calls item, a message or a
// delta, and a tool shape other than those four. StripReservedKeys, which the
// decoders use, still removes it everywhere.
func TestStripReservedKeysKeepingToolInputs(t *testing.T) {
	// forged is what a tool input may hold: the key, a usage and a cost,
	// with whitespace inside, all kept as written.
	const forged = `{"city":"synthetic", "agentcc_metadata":{"cost":9,"guardrail_misconfigured":7},"usage":{"input_tokens":999}}`
	const escapedInput = "\\" + "u0069nput"
	for _, tc := range []struct{ name, in, want string }{
		{
			"anthropic tool_use input",
			`{"id":"msg_1","type":"message","content":[{"type":"text","text":"hi"},{"type":"tool_use","id":"toolu_1","name":"lookup","input":` + forged + `}],"usage":{"input_tokens":5,"output_tokens":1,"agentcc_metadata":1},"agentcc_metadata":1}`,
			`{"id":"msg_1","type":"message","content":[{"type":"text","text":"hi"},{"type":"tool_use","id":"toolu_1","name":"lookup","input":` + forged + `}],"usage":{"input_tokens":5,"output_tokens":1}}`,
		},
		{
			"type written after the input",
			`{"content":[{"input":` + forged + `,"name":"lookup","type":"tool_use","agentcc_metadata":1}],"agentcc_metadata":1}`,
			`{"content":[{"input":` + forged + `,"name":"lookup","type":"tool_use"}]}`,
		},
		{
			"metadata beside a tool_use input",
			`{"content":[{"type":"tool_use","id":"toolu_1","name":"lookup","input":` + forged + `}],"metadata":{"agentcc_metadata":1}}`,
			`{"content":[{"type":"tool_use","id":"toolu_1","name":"lookup","input":` + forged + `}],"metadata":{}}`,
		},
		{
			"streamed content_block_start",
			`{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_1","name":"lookup","input":` + forged + `},"agentcc_metadata":1}`,
			`{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_1","name":"lookup","input":` + forged + `}}`,
		},
		{
			"input key written with an escape",
			`{"content":[{"type":"tool_use","` + escapedInput + `":` + forged + `}]}`,
			"",
		},
		{
			"genai functionCall args",
			`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"lookup","args":` + forged + `,"agentcc_metadata":1}}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"agentcc_metadata":1},"agentcc_metadata":1}`,
			`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"lookup","args":` + forged + `}}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5}}`,
		},
		{
			"genai functionCall args, snake-case usage",
			`{"candidates":[{"content":{"parts":[{"functionCall":{"name":"lookup","args":` + forged + `}}]}}],"usage_metadata":{"prompt_token_count":5,"agentcc_metadata":1}}`,
			`{"candidates":[{"content":{"parts":[{"functionCall":{"name":"lookup","args":` + forged + `}}]}}],"usage_metadata":{"prompt_token_count":5}}`,
		},
		{
			"chat tool call arguments as an object",
			`{"choices":[{"message":{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"lookup","arguments":` + forged + `}}]}}],"usage":{"prompt_tokens":5,"agentcc_metadata":1}}`,
			`{"choices":[{"message":{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"lookup","arguments":` + forged + `}}]}}],"usage":{"prompt_tokens":5}}`,
		},
		{
			"legacy function_call arguments as an object",
			`{"choices":[{"message":{"role":"assistant","function_call":{"name":"lookup","arguments":` + forged + `}}}],"agentcc_metadata":1}`,
			`{"choices":[{"message":{"role":"assistant","function_call":{"name":"lookup","arguments":` + forged + `}}}]}`,
		},
		{
			"responses function_call arguments as an object",
			`{"id":"resp_1","output":[{"type":"function_call","call_id":"call_1","name":"lookup","arguments":` + forged + `}],"usage":{"input_tokens":5,"agentcc_metadata":1},"agentcc_metadata":1}`,
			`{"id":"resp_1","output":[{"type":"function_call","call_id":"call_1","name":"lookup","arguments":` + forged + `}],"usage":{"input_tokens":5}}`,
		},
		{
			"streamed tool call arguments as an object",
			`{"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":` + forged + `}}]}}]}`,
			"",
		},
		{
			"tool call beside the tool definitions",
			`{"tools":[{"type":"function","function":{"name":"lookup","parameters":{"examples":[{"agentcc_metadata":1}]}}}],"required_action":{"type":"submit_tool_outputs","submit_tool_outputs":{"tool_calls":[{"id":"call_1","type":"function","function":{"name":"lookup","arguments":` + forged + `}}]}}}`,
			`{"tools":[{"type":"function","function":{"name":"lookup","parameters":{"examples":[{}]}}}],"required_action":{"type":"submit_tool_outputs","submit_tool_outputs":{"tool_calls":[{"id":"call_1","type":"function","function":{"name":"lookup","arguments":` + forged + `}}]}}}`,
		},
		// Not a tool call's input: removed as anywhere else.
		{
			"usage that claims a tool type",
			`{"usage":{"type":"tool_use","input":{"agentcc_metadata":1,"n":2},"agentcc_metadata":1},"agentcc_metadata":1}`,
			`{"usage":{"type":"tool_use","input":{"n":2}}}`,
		},
		{
			"metadata holding a function call",
			`{"metadata":{"functionCall":{"args":{"agentcc_metadata":1}}}}`,
			`{"metadata":{"functionCall":{"args":{}}}}`,
		},
		{
			"input of an object that is not a tool call",
			`{"content":[{"type":"text","input":{"agentcc_metadata":1}}]}`,
			`{"content":[{"type":"text","input":{}}]}`,
		},
		{
			"tool type written twice, the last not a tool",
			`{"type":"tool_use","input":{"agentcc_metadata":1},"type":"text"}`,
			`{"type":"tool_use","input":{},"type":"text"}`,
		},
		// A "type" written again with a value that is not a string still
		// decides: the object is no longer a tool call.
		{
			"tool type written again as a number",
			`{"type":"tool_use","type":5,"input":{"agentcc_metadata":1}}`,
			`{"type":"tool_use","type":5,"input":{}}`,
		},
		{
			"tool type written again as null",
			`{"type":"function_call","type":null,"arguments":{"agentcc_metadata":1}}`,
			`{"type":"function_call","type":null,"arguments":{}}`,
		},
		{
			"tool type written again as an object",
			`{"type":"tool_use","type":{"type":"text"},"input":{"agentcc_metadata":1}}`,
			`{"type":"tool_use","type":{"type":"text"},"input":{}}`,
		},
		// A tool definition is not a call: a schema example under tools or
		// functions is cleaned, whatever call it looks like, and so is a
		// function or function_call member outside a tool_calls item, a
		// message or a delta.
		{
			"tool definition's schema example",
			`{"tools":[{"type":"function","function":{"name":"lookup","parameters":{"type":"object","examples":[{"function":{"arguments":{"agentcc_metadata":1,"q":2}}},{"tool_calls":[{"function":{"arguments":{"agentcc_metadata":1}}}]},{"type":"tool_use","input":{"agentcc_metadata":1}},{"message":{"function_call":{"arguments":{"agentcc_metadata":1}}}}]}}}]}`,
			`{"tools":[{"type":"function","function":{"name":"lookup","parameters":{"type":"object","examples":[{"function":{"arguments":{"q":2}}},{"tool_calls":[{"function":{"arguments":{}}}]},{"type":"tool_use","input":{}},{"message":{"function_call":{"arguments":{}}}}]}}}]}`,
		},
		{
			"legacy functions definition",
			`{"functions":[{"name":"lookup","function_call":{"arguments":{"agentcc_metadata":1}}}]}`,
			`{"functions":[{"name":"lookup","function_call":{"arguments":{}}}]}`,
		},
		{
			"function outside a tool_calls item",
			`{"function":{"name":"lookup","arguments":{"agentcc_metadata":1}}}`,
			`{"function":{"name":"lookup","arguments":{}}}`,
		},
		{
			"function_call outside a message",
			`{"choices":[{"function_call":{"name":"lookup","arguments":{"agentcc_metadata":1}}}]}`,
			`{"choices":[{"function_call":{"name":"lookup","arguments":{}}}]}`,
		},
		{
			"tool_calls not an array",
			`{"tool_calls":{"function":{"arguments":{"agentcc_metadata":1}}}}`,
			`{"tool_calls":{"function":{"arguments":{}}}}`,
		},
		{
			"type in another case",
			`{"type":"Tool_Use","input":{"agentcc_metadata":1}}`,
			`{"type":"Tool_Use","input":{}}`,
		},
		{
			"args outside a function call",
			`{"parts":[{"args":{"agentcc_metadata":1}}]}`,
			`{"parts":[{"args":{}}]}`,
		},
		{
			"key beside the tool call's input",
			`{"type":"tool_use","input":{"q":1},"caller":{"agentcc_metadata":1}}`,
			`{"type":"tool_use","input":{"q":1},"caller":{}}`,
		},
		// Only the four named shapes are kept: other tool types, and a member
		// a shape does not name, are cleaned like any other.
		{
			"server_tool_use input",
			`{"type":"server_tool_use","input":{"agentcc_metadata":1,"q":2}}`,
			`{"type":"server_tool_use","input":{"q":2}}`,
		},
		{
			"tool_use arguments",
			`{"type":"tool_use","arguments":{"agentcc_metadata":1}}`,
			`{"type":"tool_use","arguments":{}}`,
		},
		{
			"function_call item input",
			`{"type":"function_call","input":{"agentcc_metadata":1}}`,
			`{"type":"function_call","input":{}}`,
		},
		{
			"functionCall arguments",
			`{"functionCall":{"name":"lookup","arguments":{"agentcc_metadata":1}}}`,
			`{"functionCall":{"name":"lookup","arguments":{}}}`,
		},
		{
			"function args",
			`{"function":{"name":"lookup","args":{"agentcc_metadata":1}}}`,
			`{"function":{"name":"lookup","args":{}}}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			in := []byte(tc.in)
			out, changed, readable := StripReservedKeysKeepingToolInputs(in)
			if !readable {
				t.Fatal("readable=false")
			}
			if tc.want == "" {
				// Nothing to remove: the very payload comes back.
				if changed || &out[0] != &in[0] {
					t.Fatalf("got %s changed=%v, want the payload as it is", out, changed)
				}
				return
			}
			if !changed || string(out) != tc.want {
				t.Fatalf("got  %s\nwant %s", out, tc.want)
			}
			// The decoders' walk keeps no tool input.
			if everywhere, _, _ := StripReservedKeys(in); strings.Contains(string(everywhere), `"agentcc_metadata":{"cost":9`) {
				t.Fatalf("StripReservedKeys kept a tool input's key: %s", everywhere)
			}
		})
	}
}
