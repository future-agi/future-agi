package streaming

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestRedactEventRestoresURLOnlyBehaviour(t *testing.T) {
	cases := []struct {
		name string
		raw  string
	}{
		{
			name: "anthropic_thinking_signature",
			raw:  "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"EqQBCgIYAhIM+sk-proj-SYNTHSIG9170001/Bearer SYNTHSIGBEARER917\"}}\n\n",
		},
		{
			name: "anthropic_server_tool_result",
			raw:  "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"web_search_tool_result\",\"tool_use_id\":\"srvtoolu_1\",\"content\":[{\"type\":\"web_search_result\",\"title\":\"Bearer SYNTHTOOL917\",\"encrypted_content\":\"sk-ant-SYNTHTOOL9170001\",\"url\":\"https://docs.example.invalid/guide\"}]}}\n\n",
		},
		{
			name: "gemini_grounding_metadata",
			raw:  "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ok\"}]},\"groundingMetadata\":{\"webSearchQueries\":[\"Bearer SYNTHGROUND917\"],\"groundingChunks\":[{\"web\":{\"uri\":\"https://docs.example.invalid\",\"title\":\"sk-proj-SYNTHGROUND9170001\"}}]}}],\"modelVersion\":\"gemini-3.7-flash\"}\n\n",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := RedactEvent(Event{Raw: []byte(tc.raw)})
			if string(got.Raw) != tc.raw {
				t.Errorf("RedactEvent altered non-URL event:\n got: %q\nwant: %q", got.Raw, tc.raw)
			}
		})
	}
}

func TestRedactErrorEventRedactsCredentialsWithoutURL(t *testing.T) {
	const (
		bearer = "SYNTHBEARER917ERR"
		skKey  = "sk-proj-SYNTHERR9170001"
	)

	t.Run("no_url_bearer_and_sk_key", func(t *testing.T) {
		raw := "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"insufficient_quota\",\"code\":\"insufficient_quota\",\"message\":\"Authorization: Bearer " + bearer + " rejected for " + skKey + "\"}}\n\n"
		got := RedactErrorEvent(Event{Raw: []byte(raw), Name: "error"})
		for _, secret := range []string{bearer, skKey} {
			if bytes.Contains(got.Raw, []byte(secret)) {
				t.Errorf("credential %q survived:\n%s", secret, got.Raw)
			}
		}
		if !bytes.Contains(got.Raw, []byte(`"insufficient_quota"`)) {
			t.Errorf("error code lost:\n%s", got.Raw)
		}
		_, dataLine, ok := strings.Cut(string(got.Raw), "data: ")
		if !ok {
			t.Fatalf("missing data line: %q", got.Raw)
		}
		dataLine = strings.TrimSpace(dataLine)
		if !json.Valid([]byte(dataLine)) {
			t.Errorf("redacted JSON invalid: %s", dataLine)
		}
	})

	t.Run("url_with_trailing_colon_matches_models", func(t *testing.T) {
		msg := "upstream rejected the call to https://provider.invalid/v1?alt=sse&key=SYNTHURLKEY917: permission denied"
		raw := `data: {"error":{"code":"insufficient_quota","message":"` + msg + `"}}` + "\n\n"
		got := string(RedactErrorEvent(Event{Raw: []byte(raw)}).Raw)
		want := `data: {"error":{"code":"insufficient_quota","message":"` + models.RedactCredentials(msg) + `"}}` + "\n\n"
		if got != want {
			t.Errorf("RedactErrorEvent:\n got: %q\nwant: %q", got, want)
		}
	})
}
