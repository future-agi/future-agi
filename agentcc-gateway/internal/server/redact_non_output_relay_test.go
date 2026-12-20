package server

import (
	"bytes"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func TestNonOutputRelayFramesAndBodiesRedactedAsFailureText(t *testing.T) {
	const (
		skKey  = "sk-proj-SYNTHNONOUTPUT917001"
		bearer = "SYNTHBEARERNONOUT917"
	)

	t.Run("anthropic_unknown_event_redacts_non_url_credentials", func(t *testing.T) {
		raw := "event: vendor_notice\ndata: {\"detail\":\"Authorization: Bearer " + bearer + " rejected for " + skKey + "\"}\n\n"
		got := redactAnthropicRelayedEvent(streaming.Event{Raw: []byte(raw), Name: "vendor_notice"})
		for _, secret := range []string{skKey, bearer} {
			if bytes.Contains(got.Raw, []byte(secret)) {
				t.Errorf("credential %q survived in unknown Anthropic event:\n%s", secret, got.Raw)
			}
		}
	})

	t.Run("anthropic_output_frame_stays_byte_for_byte", func(t *testing.T) {
		raw := "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"example " + skKey + "\"}}\n\n"
		got := redactAnthropicRelayedEvent(streaming.Event{Raw: []byte(raw), Name: "content_block_delta"})
		if string(got.Raw) != raw {
			t.Errorf("Anthropic output frame altered:\n got: %q\nwant: %q", got.Raw, raw)
		}
	})

	t.Run("genai_no_data_and_non_json_redacts_non_url_credentials", func(t *testing.T) {
		cases := []struct {
			name string
			raw  string
		}{
			{
				name: "no_data_comment",
				raw:  ": upstream rejected Bearer " + bearer + " (" + skKey + ")\n\n",
			},
			{
				name: "non_json_data",
				raw:  "data: upstream failed with Authorization: Bearer " + bearer + " key=" + skKey + "\n\n",
			},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				got := redactGenAIRelayedEvent(streaming.Event{Raw: []byte(tc.raw)})
				for _, secret := range []string{skKey, bearer} {
					if bytes.Contains(got.Raw, []byte(secret)) {
						t.Errorf("credential %q survived in GenAI %s:\n%s", secret, tc.name, got.Raw)
					}
				}
			})
		}
	})

	t.Run("genai_output_frame_stays_byte_for_byte", func(t *testing.T) {
		raw := "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"example " + skKey + "\"}]}}]}\n\n"
		got := redactGenAIRelayedEvent(streaming.Event{Raw: []byte(raw)})
		if string(got.Raw) != raw {
			t.Errorf("GenAI output frame altered:\n got: %q\nwant: %q", got.Raw, raw)
		}
	})

	t.Run("responses_non_api_frame_and_200_detail_body_redact_credentials", func(t *testing.T) {
		rawFrame := "data: {\"detail\":\"Authorization: Bearer " + bearer + " key " + skKey + "\"}\n\n"
		gotFrame := redactResponsesStreamEvent(streaming.Event{Raw: []byte(rawFrame)}, false)
		for _, secret := range []string{skKey, bearer} {
			if bytes.Contains(gotFrame.Raw, []byte(secret)) {
				t.Errorf("credential %q survived in Responses non-API frame:\n%s", secret, gotFrame.Raw)
			}
		}

		rawBody := `{"detail":"Authorization: Bearer ` + bearer + ` rejected ` + skKey + `"}`
		gotBody := redactResponsesBody([]byte(rawBody))
		for _, secret := range []string{skKey, bearer} {
			if bytes.Contains(gotBody, []byte(secret)) {
				t.Errorf("credential %q survived in /v1/responses 200 non-response body:\n%s", secret, gotBody)
			}
		}

		responseBody := `{"id":"resp_1","object":"response","output":[{"type":"message","content":[{"type":"output_text","text":"example ` + skKey + `"}]}]}`
		gotResp := redactResponsesBody([]byte(responseBody))
		if string(gotResp) != responseBody {
			t.Errorf("/v1/responses response body altered:\n got: %q\nwant: %q", gotResp, responseBody)
		}
	})

	t.Run("assistants_non_thread_frame_and_non_data_line_redact_credentials", func(t *testing.T) {
		rawNonThread := "event: notice\ndata: {\"detail\":\"Bearer " + bearer + " " + skKey + "\"}\n\n"
		gotNonThread := redactAssistantsRelayFrame(streaming.Event{Raw: []byte(rawNonThread), Name: "notice"})
		for _, secret := range []string{skKey, bearer} {
			if bytes.Contains(gotNonThread.Raw, []byte(secret)) {
				t.Errorf("credential %q survived in Assistants non-thread frame:\n%s", secret, gotNonThread.Raw)
			}
		}

		rawThreadWithComment := ": proxy Bearer " + bearer + " " + skKey + "\ndata: {\"object\":\"thread.message.delta\",\"delta\":{\"content\":[{\"type\":\"text\",\"text\":{\"value\":\"ok\"}}]}}\n\n"
		gotThreadWithComment := redactAssistantsRelayFrame(streaming.Event{Raw: []byte(rawThreadWithComment)})
		for _, secret := range []string{skKey, bearer} {
			if bytes.Contains(gotThreadWithComment.Raw, []byte(secret)) {
				t.Errorf("credential %q survived in Assistants non-data line:\n%s", secret, gotThreadWithComment.Raw)
			}
		}
		if !bytes.Contains(gotThreadWithComment.Raw, []byte(`"thread.message.delta"`)) {
			t.Errorf("Assistants thread payload lost:\n%s", gotThreadWithComment.Raw)
		}
	})

	t.Run("redact_answer_non_json_body_redacts_credentials", func(t *testing.T) {
		raw := "upstream proxy rejected Authorization: Bearer " + bearer + " for " + skKey + " at https://api.example.invalid/v1"
		got := redactAnswerErrors([]byte(raw))
		for _, secret := range []string{skKey, bearer} {
			if bytes.Contains(got, []byte(secret)) {
				t.Errorf("credential %q survived in non-JSON redactAnswerErrors:\n%s", secret, got)
			}
		}
	})
}
