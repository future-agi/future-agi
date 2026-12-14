package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
)

func TestSuccessfulRelayEventsPreserveNonOutputMetadataByteIdentical(t *testing.T) {
	t.Run("anthropic_stream_thinking_signature_and_server_tool_result", func(t *testing.T) {
		sigFrame := "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"EqQBCgIYAhIM+sk-proj-SYNTHSIG9170001/Bearer SYNTHSIGBEARER917\"}}\n\n"
		toolFrame := "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"web_search_tool_result\",\"tool_use_id\":\"srvtoolu_1\",\"content\":[{\"type\":\"web_search_result\",\"title\":\"Bearer SYNTHTOOL917\",\"encrypted_content\":\"sk-ant-SYNTHTOOL9170001\",\"url\":\"https://docs.example.invalid/guide\"}]}}\n\n"
		citeFrame := "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":2,\"delta\":{\"type\":\"citations_delta\",\"citation\":{\"type\":\"web_search_result_location\",\"cited_text\":\"Bearer SYNTHCIT917 sk-proj-SYNTHCIT9170001\",\"title\":\"Result\",\"url\":\"https://docs.example.invalid/cite\"}}}\n\n"
		stopFrame := "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
		stream := reAnthHead + sigFrame + toolFrame + citeFrame + stopFrame

		got := rfasRelay(t, stream)
		if got.status != http.StatusOK {
			t.Fatalf("status = %d, want 200: %s", got.status, got.body)
		}
		if got.body != stream {
			t.Errorf("successful Anthropic stream altered:\n got: %q\nwant: %q", got.body, stream)
		}
	})

	t.Run("anthropic_nonstream_thinking_signature_and_server_tool_result", func(t *testing.T) {
		message := `{"id":"msg_sig_917","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"thinking","thinking":"step","signature":"EqQBCgIYAhIM+sk-proj-SYNTHSIG9170001/Bearer SYNTHSIGBEARER917"},{"type":"web_search_tool_result","tool_use_id":"srvtoolu_1","content":[{"type":"web_search_result","title":"Bearer SYNTHTOOL917","encrypted_content":"sk-ant-SYNTHTOOL9170001"}]}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":5,"output_tokens":7}}`
		got := rf2nAnthNonStream(t, "/v1/messages", message)
		if got.status != http.StatusOK || got.body != message {
			t.Errorf("successful Anthropic message altered (%d):\n got: %q\nwant: %q", got.status, got.body, message)
		}
	})

	t.Run("gemini_stream_grounding_metadata", func(t *testing.T) {
		chunk := `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"answer"}]},"finishReason":"STOP","groundingMetadata":{"webSearchQueries":["Bearer SYNTHGROUND917"],"groundingChunks":[{"web":{"uri":"https://docs.example.invalid","title":"sk-proj-SYNTHGROUND9170001"}}]}}],"modelVersion":"gemini-3.7-flash"}` + "\n\n"
		stream := rf2nGenAIHead + chunk

		got := rf2nGenAIRelay(t, stream)
		if got.status != http.StatusOK {
			t.Fatalf("status = %d, want 200: %s", got.status, got.body)
		}
		if got.body != stream {
			t.Errorf("successful Gemini stream with groundingMetadata altered:\n got: %q\nwant: %q", got.body, stream)
		}
	})
}

func TestErrorEventsAndBodiesWithoutURLRedactCredentials(t *testing.T) {
	const (
		bearer = "SYNTHBEARER917NOURL"
		skKey  = "sk-proj-SYNTHNOURL9170001"
		msg    = "Authorization: Bearer " + bearer + " denied for " + skKey
	)

	checkClean := func(t *testing.T, label, text string) {
		t.Helper()
		for _, secret := range []string{bearer, skKey} {
			if strings.Contains(text, secret) {
				t.Errorf("%s leaked %q:\n%s", label, secret, text)
			}
		}
		if !strings.Contains(text, "insufficient_quota") {
			t.Errorf("%s lost error code insufficient_quota:\n%s", label, text)
		}
		if strings.Contains(text, "REDACTEDREDACTED") {
			t.Errorf("%s repeated REDACTED placeholder:\n%s", label, text)
		}
	}

	t.Run("anthropic_stream_error_event_no_url", func(t *testing.T) {
		errFrame := "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"insufficient_quota\",\"message\":\"" + msg + "\"}}\n\n"
		got := rfasRelay(t, reAnthHead+errFrame)
		if got.status != http.StatusOK {
			t.Fatalf("status = %d, want 200: %s", got.status, got.body)
		}
		checkClean(t, "anthropic stream error", got.body)
		_, rest, ok := strings.Cut(got.body, "event: error\ndata: ")
		if !ok {
			t.Fatalf("missing error event: %s", got.body)
		}
		line, _, _ := strings.Cut(rest, "\n")
		if !json.Valid([]byte(line)) {
			t.Errorf("invalid JSON in redacted error event: %s", line)
		}
	})

	t.Run("anthropic_200_error_body_no_url", func(t *testing.T) {
		errBody := `{"type":"error","error":{"type":"insufficient_quota","message":"` + msg + `"}}`
		for _, path := range []string{"/v1/messages", "/v1/messages/count_tokens"} {
			got := rf2nAnthNonStream(t, path, errBody)
			if !json.Valid([]byte(got.body)) {
				t.Fatalf("%s returned invalid JSON: %s", path, got.body)
			}
			checkClean(t, path+" 200 error body", got.body)
		}
	})

	t.Run("gemini_stream_error_object_no_url", func(t *testing.T) {
		errFrame := `data: {"error":{"code":429,"status":"RESOURCE_EXHAUSTED","message":"insufficient_quota: ` + msg + `"}}` + "\n\n"
		got := rf2nGenAIRelay(t, rf2nGenAIHead+errFrame)
		if got.status != http.StatusOK {
			t.Fatalf("status = %d, want 200: %s", got.status, got.body)
		}
		checkClean(t, "gemini stream error", got.body)
		idx := strings.LastIndex(got.body, "data: ")
		if idx < 0 {
			t.Fatalf("missing data frame: %s", got.body)
		}
		line, _, _ := strings.Cut(got.body[idx+len("data: "):], "\n")
		if !json.Valid([]byte(line)) {
			t.Errorf("invalid JSON in gemini error frame: %s", line)
		}
	})

	t.Run("responses_stream_error_and_failed_no_url", func(t *testing.T) {
		var script atomic.Pointer[string]
		upstream := reRespUpstream(t, &script)
		gateway := streamingGateway(t, upstream.URL)

		shapes := []struct {
			name  string
			frame string
		}{
			{
				name:  "event_error",
				frame: "event: error\ndata: {\"type\":\"error\",\"code\":\"insufficient_quota\",\"message\":\"" + msg + "\",\"param\":null}\n\n",
			},
			{
				name:  "event_response_failed",
				frame: "event: response.failed\ndata: {\"type\":\"response.failed\",\"sequence_number\":2,\"response\":{\"id\":\"resp_fail_no_url\",\"object\":\"response\",\"status\":\"failed\",\"model\":\"gpt-4o\",\"error\":{\"code\":\"insufficient_quota\",\"message\":\"" + msg + "\"}}}\n\n",
			},
		}
		for _, sh := range shapes {
			t.Run(sh.name, func(t *testing.T) {
				frames := sh.frame
				script.Store(&frames)
				resp, body := postStream(t, gateway, b3ResponsesRoute, nil)
				if resp.StatusCode != http.StatusOK {
					t.Fatalf("status = %d, want 200: %s", resp.StatusCode, body)
				}
				checkClean(t, sh.name, body)
				idx := strings.LastIndex(body, "data: ")
				if idx < 0 {
					t.Fatalf("missing data frame: %s", body)
				}
				line, _, _ := strings.Cut(body[idx+len("data: "):], "\n")
				if !json.Valid([]byte(line)) {
					t.Errorf("invalid JSON in %s: %s", sh.name, line)
				}
			})
		}
	})

	t.Run("responses_nonstream_error_object_no_url", func(t *testing.T) {
		var script atomic.Pointer[string]
		srv := rnsResponsesGateway(t, &script)
		errBody := `{"object":"error","code":"insufficient_quota","type":"insufficient_quota","message":"` + msg + `"}`
		script.Store(&errBody)

		w := objCall(t, srv, http.MethodPost, "/v1/responses", objKeyA, `{"model":"gpt-4o","input":"hi"}`, nil)
		if w.Code != http.StatusOK || !json.Valid(w.Body.Bytes()) {
			t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
		}
		checkClean(t, "responses nonstream error object", w.Body.String())
	})
}

func TestLastErrorAndAnswerErrorsWithoutURLRedactCredentials(t *testing.T) {
	const (
		bearer = "SYNTHBEARER917LASTERR"
		skKey  = "sk-proj-SYNTHLASTERR9170001"
		msg    = "Authorization: Bearer " + bearer + " denied for " + skKey
	)

	checkClean := func(t *testing.T, label, text string) {
		t.Helper()
		for _, secret := range []string{bearer, skKey} {
			if strings.Contains(text, secret) {
				t.Errorf("%s leaked %q:\n%s", label, secret, text)
			}
		}
		if !strings.Contains(text, "insufficient_quota") {
			t.Errorf("%s lost error code insufficient_quota:\n%s", label, text)
		}
		if strings.Contains(text, "REDACTEDREDACTED") {
			t.Errorf("%s repeated REDACTED placeholder:\n%s", label, text)
		}
	}

	t.Run("responses_served_and_stored_error_no_url", func(t *testing.T) {
		var script atomic.Pointer[string]
		srv := rnsResponsesGateway(t, &script)

		failedBody := `{"id":"resp_nourl_917","object":"response","created_at":1700000000,"status":"failed","model":"gpt-4o","error":{"code":"insufficient_quota","message":"` + msg + `"},"output":[],"usage":{"input_tokens":1,"output_tokens":0,"total_tokens":1}}`
		script.Store(&failedBody)

		created := objCall(t, srv, http.MethodPost, "/v1/responses", objKeyA, `{"model":"gpt-4o","input":"hi"}`, nil)
		if created.Code != http.StatusOK || !json.Valid(created.Body.Bytes()) {
			t.Fatalf("POST /v1/responses status=%d body=%s", created.Code, created.Body.String())
		}
		checkClean(t, "POST /v1/responses", created.Body.String())

		// Seed a raw stored response with no URL in its error and read it back.
		rawStored := `{"id":"resp_stored_nourl_917","object":"response","created_at":1700000000,"status":"failed","model":"gpt-4o","error":{"code":"insufficient_quota","message":"` + msg + `"},"output":[]}`
		if !srv.handlers.responsesStore.Put("resp_stored_nourl_917", objOrgA, []byte(rawStored)) {
			t.Fatal("failed seeding stored response")
		}
		read := objCall(t, srv, http.MethodGet, "/v1/responses/resp_stored_nourl_917", objKeyA, "", nil)
		if read.Code != http.StatusOK || !json.Valid(read.Body.Bytes()) {
			t.Fatalf("GET /v1/responses status=%d body=%s", read.Code, read.Body.String())
		}
		checkClean(t, "GET /v1/responses stored", read.Body.String())

		// Successful answer content without URL stays byte-identical.
		okBody := `{"id":"resp_ok_nourl_917","object":"response","created_at":1700000000,"status":"completed","model":"gpt-4o","error":null,"output":[{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"output_text","text":"example Bearer SYNTHOK917 and sk-proj-SYNTHOK9170001","annotations":[]}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`
		script.Store(&okBody)
		okResp := objCall(t, srv, http.MethodPost, "/v1/responses", objKeyA, `{"model":"gpt-4o","input":"hi"}`, nil)
		if okResp.Code != http.StatusOK || !bytes.Equal(okResp.Body.Bytes(), []byte(okBody)) {
			t.Errorf("successful Responses body altered:\n got: %s\nwant: %s", okResp.Body.String(), okBody)
		}
	})

	t.Run("responses_stream_item_error_no_url_and_output_kept", func(t *testing.T) {
		var script atomic.Pointer[string]
		upstream := reRespUpstream(t, &script)
		gateway := streamingGateway(t, upstream.URL)

		itemErr := "event: response.output_item.done\ndata: {\"type\":\"response.output_item.done\",\"sequence_number\":2,\"output_index\":0,\"item\":{\"id\":\"mcp_1\",\"type\":\"mcp_call\",\"server_label\":\"docs\",\"name\":\"search\",\"arguments\":\"{}\",\"output\":\"keep Bearer SYNTHOUT917 sk-proj-SYNTHOUT9170001\",\"error\":\"insufficient_quota: " + msg + "\"}}\n\n"
		script.Store(&itemErr)
		resp, body := postStream(t, gateway, b3ResponsesRoute, nil)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("status = %d, want 200: %s", resp.StatusCode, body)
		}
		checkClean(t, "responses stream item error", body)
		if !strings.Contains(body, "keep Bearer SYNTHOUT917 sk-proj-SYNTHOUT9170001") {
			t.Errorf("item output was altered:\n%s", body)
		}
		idx := strings.LastIndex(body, "data: ")
		if idx < 0 {
			t.Fatalf("missing data frame: %s", body)
		}
		line, _, _ := strings.Cut(body[idx+len("data: "):], "\n")
		if !json.Valid([]byte(line)) {
			t.Errorf("invalid JSON in item error frame: %s", line)
		}
	})

	t.Run("assistants_stream_last_error_no_url_and_message_kept", func(t *testing.T) {
		expired := "event: thread.run.expired\ndata: {\"id\":\"run_exp_917\",\"object\":\"thread.run\",\"status\":\"expired\",\"last_error\":{\"code\":\"insufficient_quota\",\"message\":\"" + msg + "\"}}\n\n"
		failed := "event: thread.run.failed\ndata: {\"id\":\"run_fail_917\",\"object\":\"thread.run\",\"status\":\"failed\",\"last_error\":{\"code\":\"insufficient_quota\",\"message\":\"" + msg + "\"}}\n\n"
		msgDelta := "event: thread.message.delta\ndata: {\"id\":\"msg_1\",\"object\":\"thread.message.delta\",\"delta\":{\"content\":[{\"index\":0,\"type\":\"text\",\"text\":{\"value\":\"Bearer SYNTHMSG917 sk-proj-SYNTHMSG9170001\"}}]}}\n\n"

		for name, frame := range map[string]string{
			"expired_last_error": expired,
			"failed_last_error":  failed,
		} {
			t.Run(name, func(t *testing.T) {
				status, body := reAsstRelay(t, b3AsstRunCreated+msgDelta+frame+"event: done\ndata: [DONE]\n\n")
				if status != http.StatusOK {
					t.Fatalf("status = %d, want 200: %s", status, body)
				}
				checkClean(t, name, body)
				if !strings.Contains(body, msgDelta) {
					t.Errorf("successful message delta altered:\n%s", body)
				}
			})
		}
	})

	t.Run("nonstream_assistants_and_vector_store_last_error_no_url", func(t *testing.T) {
		runBody := `{"id":"run_917","object":"thread.run","status":"failed","last_error":{"code":"insufficient_quota","message":"` + msg + `"}}`
		srv := rnsAssistantsGateway(t, func(*http.Request) string { return runBody })
		w := objCall(t, srv, http.MethodGet, "/v1/threads/thread_1/runs/run_917", rnsAsstKey, "", nil)
		if w.Code != http.StatusOK || !json.Valid(w.Body.Bytes()) {
			t.Fatalf("GET run status=%d body=%s", w.Code, w.Body.String())
		}
		checkClean(t, "nonstream assistants last_error", w.Body.String())

		fileBody := `{"object":"list","data":[{"id":"file_917","object":"vector_store.file","status":"failed","last_error":{"code":"insufficient_quota","message":"` + msg + `"}}],"has_more":false}`
		srvFile := rnsAssistantsGateway(t, func(*http.Request) string { return fileBody })
		wf := objCall(t, srvFile, http.MethodGet, "/v1/vector_stores/vs_1/files", rnsAsstKey, "", nil)
		if wf.Code != http.StatusOK || !json.Valid(wf.Body.Bytes()) {
			t.Fatalf("GET vector store files status=%d body=%s", wf.Code, wf.Body.String())
		}
		checkClean(t, "nonstream vector store last_error", wf.Body.String())
	})
}
