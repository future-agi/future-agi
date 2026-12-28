package providers_test

import (
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// OpenAI and Azure get the options that their own pages name. Another host gets none, and
// every field when its owner asks for that.
func TestWhichMediaOptionsAProviderGets(t *testing.T) {
	type takes interface {
		MediaOptions(models.MediaCall) ([]string, bool)
	}
	for _, tc := range []struct {
		format, host string
		all          bool
		picture      string // one that it gets
		none         bool
	}{
		{"openai", "https://api.openai.com", false, "moderation", false},
		{"openai", "https://eu.api.openai.com", false, "moderation", false},
		{"openai", "https://litellm.example.com", false, "", true},
		{"openai", "https://api.openai.com.example.com", false, "", true},
		{"openai", "https://litellm.example.com", true, "", false},
		{"openai", "https://api.openai.com", true, "", false},
		{"azure", "https://res.openai.azure.com", false, "moderation", false},
		{"openai", "https://res.openai.azure.com/openai/v1", false, "moderation", false},
		{"openai", "https://res.openai.azure.com.example.com/openai/v1", false, "", true},
		{"azure", "https://proxy.example.com", false, "", true},
		{"azure", "https://proxy.example.com", true, "", false},
	} {
		cfg := config.ProviderConfig{BaseURL: tc.host, APIKey: "k", APIFormat: tc.format, PassUnknownOptions: tc.all}
		var p takes
		var err error
		if tc.format == "azure" {
			p, err = azure.New("p", cfg)
		} else {
			p, err = openai.New("p", cfg)
		}
		if err != nil {
			t.Fatal(err)
		}
		for _, call := range []models.MediaCall{models.PictureCall, models.SpeechCall, models.TranscriptionCall} {
			documented, all := p.MediaOptions(call)
			if all != tc.all || (len(documented) == 0) != (tc.none || tc.all) || slices.Contains(documented, "svg") || slices.Contains(documented, "frame_count") || slices.Contains(documented, "stream") {
				t.Errorf("%s at %s, all fields %t: %q, %t", tc.format, tc.host, tc.all, documented, all)
			}
		}
		// Only OpenAI's own page has these two, and Azure's names what a transcript includes.
		if pictures, _ := p.MediaOptions(models.PictureCall); slices.Contains(pictures, "safety_identifier") != (tc.picture != "" && !strings.Contains(tc.host, "azure")) {
			t.Errorf("%s at %s: pictures %q", tc.format, tc.host, pictures)
		}
		if words, _ := p.MediaOptions(models.TranscriptionCall); slices.Contains(words, "include") != (tc.picture != "") || slices.Contains(words, "known_speaker_names") {
			t.Errorf("%s at %s: transcriptions %q", tc.format, tc.host, words)
		}
		if documented, _ := p.MediaOptions(models.PictureCall); tc.picture != "" && !slices.Contains(documented, tc.picture) {
			t.Errorf("%s: %q, want %s among them", tc.host, documented, tc.picture)
		}
	}
}
