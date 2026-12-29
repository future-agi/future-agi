package bedrock

import (
	"strings"
	"testing"
)

func TestSecurityRedTeam_StreamExceptionRedactsCredentialsAndCapsLength(t *testing.T) {
	secret := "redteam-bedrock-secret-5544332211"
	payload := `{"message":"failed calling https://acct:` + secret + `@bedrock.internal.test/invoke ` + strings.Repeat("X", 2000) + `"}`
	state := &bedrockStreamState{}
	_, _, err := state.parseStreamPayload(&eventStreamMessage{
		Headers: map[string]string{":message-type": "exception"},
		Payload: []byte(payload),
	})
	if err == nil {
		t.Fatal("expected non-nil error for bedrock exception")
	}
	if strings.Contains(err.Error(), secret) {
		t.Fatalf("expected bedrock exception credentials to be redacted, got: %q", err.Error())
	}
	if len(err.Error()) > 540 {
		t.Fatalf("expected bedrock exception error to be length-capped, got %d bytes", len(err.Error()))
	}
}
