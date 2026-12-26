package requestview

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The checks read what an option says. A setting says nothing, and a sound or a picture is
// no text. An option that a provider reads as text is always read.
func TestSettingsAreNoTexts(t *testing.T) {
	sound := base64.StdEncoding.EncodeToString([]byte("RIFF some sound"))
	for option, want := range map[string][]string{
		`"output_format":"webp"`: nil, `"size":"1024x1536"`: nil, `"seed":7`: nil, `"moderation":"low"`: nil, `"aspect":"16:9"`: nil, `"x":""`: nil,
		`"note":"say it slowly"`: {"say it slowly"}, `"note":"alice@example.com"`: {"alice@example.com"}, `"note":"123-45-6789"`: {"123-45-6789"},
		`"note":"猫"`: {"猫"}, `"note":"AKIA0123456789ABCDEF"`: {"AKIA0123456789ABCDEF"},
		`"hotwords":["Ada","Ben"]`:                                {"Ada", "Ben"},
		`"instructions":"Sing"`:                                   {"Sing"},
		`"x":{"b":[1,{"instructions":"low"}],"a":"low"}`:          {"low"},
		`"x":{"a name of words":1}`:                               {"a name of words"},
		`"voice_sample":"data:audio/wav;base64,` + sound + `"`:    nil,
		`"voice_sample":"data:image/png;base64,QUJD"`:             nil,
		`"voice_sample":"data:audio/wav;base64,QUI"`:              nil,
		`"voice_sample":"data:audio/wav;base64,say it"`:           {"data:audio/wav;base64,say it"},
		`"voice_sample":"data:audio/wav;base64,QUJD\nQUJD"`:       {"data:audio/wav;base64,QUJD\nQUJD"},
		`"voice_sample":"data:audio/wav;base64,"`:                 {"data:audio/wav;base64,"},
		`"voice_sample":"data:;base64,QUJD"`:                      {"data:;base64,QUJD"},
		`"voice_sample":"data:text/plain;base64,QUJD"`:            {"data:text/plain;base64,QUJD"},
		`"voice_sample":"data:audio/wav;x=say it;base64,QUJD"`:    {"data:audio/wav;x=say it;base64,QUJD"},
		`"instructions":"data:audio/wav;base64,` + sound + `"`:    {"data:audio/wav;base64," + sound},
		`"negative_prompt":"data:audio/wav;base64,` + sound + `"`: {"data:audio/wav;base64," + sound},
	} {
		var picture models.ImageRequest
		if err := json.Unmarshal([]byte(`{"model":"m","prompt":"a ferry",`+option+`}`), &picture); err != nil {
			t.Fatal(option, err)
		}
		fields, reason := Image(&picture).read()
		var got []string
		for _, field := range fields[1:] {
			got = append(got, field.Text)
			if !field.Option {
				t.Errorf("%s is read as what the caller says", field.At)
			}
		}
		if !slices.Equal(got, want) || reason != "" {
			t.Errorf("%s: %q, want %q", option, got, want)
		}
	}
	form := &models.TranscriptionRequest{Options: models.FormOptions{"hotwords[]": {"Ada"}, "language_hint": {"en"}, "note": {"say it", "low"}}}
	fields, _ := Transcription(form).read()
	var got []string
	for _, field := range fields[1:] {
		got = append(got, field.Text)
	}
	if !slices.Equal(got, []string{"Ada", "say it"}) {
		t.Errorf("a form: %q", got)
	}
	if fields[2].Set("sing it"); form.Options["note"][0] != "sing it" || form.Options["note"][1] != "low" {
		t.Errorf("a rewrite: %v", form.Options)
	}
}

// Many rewritten texts of one option are written back at once.
func TestARewriteOfAListTakesNoTime(t *testing.T) {
	notes := make([]string, 20000)
	for i := range notes {
		notes[i] = fmt.Sprintf("write to %d", i)
	}
	raw, _ := json.Marshal(map[string]any{"n": 1.5, "notes": notes})
	speech := &models.SpeechRequest{Input: "good day", Options: models.MediaOptions{"x": raw, "instructions": json.RawMessage(`"slowly now"`)}}
	view := Speech(speech)
	chat, _ := view.ChatRequest(context.Background())
	if len(chat.Messages) != len(notes)+2 {
		t.Fatalf("%d texts", len(chat.Messages))
	}
	for i := range chat.Messages {
		chat.Messages[i].Content = json.RawMessage(`"***"`)
	}
	start := time.Now()
	if err := view.ApplyChecks(); err != nil {
		t.Fatal(err)
	}
	if took := time.Since(start); took > 5*time.Second {
		t.Errorf("it took %v", took)
	}
	if x := string(speech.Options["x"]); speech.Input != "***" || string(speech.Options["instructions"]) != `"***"` || !strings.HasPrefix(x, `{"n":1.5,"notes":["***","***",`) || strings.Contains(x, "write") {
		t.Errorf("written as %.80s and %s", x, speech.Options["instructions"])
	}
}
