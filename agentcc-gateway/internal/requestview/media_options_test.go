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
	noise := make([]byte, 3000)
	for i := range noise {
		noise[i] = byte(i * i >> 3)
	}
	sample := base64.StdEncoding.EncodeToString(noise)
	padded := base64.StdEncoding.EncodeToString(noise[1:])
	safe := strings.NewReplacer("+", "-", "/", "_").Replace(sample)
	recording := "data:audio/webm;codecs=opus;base64," + sound
	lines := sample[:1500] + "\r\n" + sample[1500:3000] + "\r\n" + sample[3000:]
	twoCodecs := "data:video/webm; codecs=vp9,opus;base64," + sound
	var persons []string // one in each line, without a space or a full stop
	for i := range 61 {
		persons = append(persons, fmt.Sprintf("Ada-Lovelace-%c+1415555%04d", 65+i%26, 100+i))
	}
	list := strings.Join(persons, "\n")
	samples := []string{sample, padded + "\n", sample[:1000], sample + "\n", lines, sample + "\r\n", safe, recording, "data:audio/wav;base64," + lines, twoCodecs, "data:application/octet-stream;x=1;base64,QUJD",
		sample + "\n+14155550100", "data:audio/wav;base64,4111111111111111", "data:audio/wav;x=7;y=8;base64,QUJD"}
	together := strings.Repeat("sayitslowlynow", 100)
	for option, want := range map[string][]string{
		`"output_format":"webp"`: nil, `"size":"1024x1536"`: nil, `"seed":7`: nil, `"moderation":"low"`: nil, `"aspect":"16:9"`: nil, `"x":""`: nil,
		`"note":"say it slowly"`: {"say it slowly"}, `"note":"alice@example.com"`: {"alice@example.com"}, `"note":"123-45-6789"`: {"123-45-6789"},
		`"note":"猫"`: {"猫"}, `"note":"AKIA0123456789ABCDEF"`: {"AKIA0123456789ABCDEF"},
		`"hotwords":["Ada","Ben"]`:                                           {"Ada", "Ben"},
		`"instructions":"Sing"`:                                              {"Sing"},
		`"x":{"b":[1,{"instructions":"low"}],"a":"low"}`:                     {"low"},
		`"x":{"a name of words":1}`:                                          {"a name of words"},
		`"x":{"silence_duration_ms":1,"top_k":2,"a.b":3}`:                    nil,
		`"x":{"123-45-6789":1,"say-it-slowly-now":2}`:                        {"123-45-6789", "say-it-slowly-now"},
		`"x":{"AKIA0123456789ABCDEF":"low"}`:                                 {"AKIA0123456789ABCDEF"},
		`"say-it-slowly-now":1`:                                              {"say-it-slowly-now"},
		`"hotwords":[{"word":"Ada","boost":2}]`:                              {"word", "Ada", "boost"},
		`"x":{"hotwords":{"Ada":{"like":"Eda"}}}`:                            {"Ada", "like", "Eda"},
		`"voice_sample":"` + sample + `"`:                                    {sample},
		`"voice_sample":["` + sample[:1000] + `"]`:                           {sample[:1000]},
		`"voice_sample":"` + sample[:996] + `"`:                              {sample[:996]},
		`"voice_sample":"` + padded + `\n"`:                                  {padded + "\n"},
		`"voice_sample":"` + sample + `\n"`:                                  {sample + "\n"},
		`"voice_sample":"` + sample + `."`:                                   {sample + "."},
		`"voice_sample":"` + strings.ReplaceAll(lines, "\r\n", `\r\n`) + `"`: {lines},
		`"voice_sample":"data:audio/wav;base64,` + strings.ReplaceAll(lines, "\r\n", `\r\n`) + `"`: {"data:audio/wav;base64," + lines},
		`"voice_sample":"` + sample[:1500] + `\r\n` + sample[1500:] + `"`:                          {sample[:1500] + "\r\n" + sample[1500:]},
		`"voice_sample":"` + sample[:1500] + `\n` + sample[1500:2500] + `\n` + sample[2500:] + `"`: {sample[:1500] + "\n" + sample[1500:2500] + "\n" + sample[2500:]},
		`"voice_sample":"` + twoCodecs + `"`:                                                       {" codecs=vp9,opus", twoCodecs},
		`"voice_sample":"` + strings.Join(persons, `\n`) + `"`:                                     {list},
		`"voice_sample":"data:audio/wav;base64,` + strings.Join(persons, `\n`) + `"`:               {"data:audio/wav;base64," + list},
		`"voice_sample":"` + safe + `"`:                                                            {safe},
		`"voice_sample":"` + safe[:1000] + `/+"`:                                                   {safe[:1000] + "/+"},
		`"voice_sample":"` + recording + `"`:                                                       {"codecs=opus", recording},
		`"voice_sample":"data:application/octet-stream;x=1;base64,QUJD"`:                           {"x=1", "data:application/octet-stream;x=1;base64,QUJD"},
		`"Hotwords":["Ada"],"x":{"Instructions":"low"}`:                                            {"Ada", "low"},
		`"voice_sample":"` + together + `"`:                                                        {together},
		`"voice_sample":"` + together + `+1"`:                                                      {together + "+1"},
		`"voice_sample":"` + strings.ToUpper(together) + `+1"`:                                     {strings.ToUpper(together) + "+1"},
		`"voice_sample":"` + together + `Now1"`:                                                    {together + "Now1"},
		`"voice_sample":"` + together + `Now+"`:                                                    {together + "Now+"},
		`"instructions":"` + sample + `"`:                                                          {sample},
		`"voice_sample":"data:audio/wav;base64,` + sound + `"`:                                     nil,
		`"voice_sample":"data:image/png;base64,QUJD"`:                                              nil,
		`"voice_sample":"data:audio/wav;base64,QUI"`:                                               nil,
		`"voice_sample":"data:audio/wav;base64,say it"`:                                            {"data:audio/wav;base64,say it"},
		`"voice_sample":"data:audio/wav;base64,QUJD\nQUJD"`:                                        {"data:audio/wav;base64,QUJD\nQUJD"},
		`"voice_sample":"` + sample + `\n+14155550100"`:                                            {"+14155550100", sample + "\n+14155550100"},
		`"voice_sample":"data:audio/wav;base64,4111111111111111"`:                                  {"4111111111111111", "data:audio/wav;base64,4111111111111111"},
		`"voice_sample":"data:audio/wav;x=7;y=8;base64,QUJD"`:                                      {"x=7\ny=8", "data:audio/wav;x=7;y=8;base64,QUJD"},
		`"safety_identifier":"5f4dcc3b5aa765d61d8327deb882cf99"`:                                   {"5f4dcc3b5aa765d61d8327deb882cf99"},
		`"safety_identifier":["5f4dcc3b5aa765d61d8327deb882cf99"]`:                                 {"5f4dcc3b5aa765d61d8327deb882cf99"},
		`"safety_identifier":{"id":"5f4dcc3b5aa765d61d8327deb882cf99"}`:                            {"5f4dcc3b5aa765d61d8327deb882cf99"},
		`"voice_sample":"data:audio/wav;base64,"`:                                                  {"data:audio/wav;base64,"},
		`"voice_sample":"data:;base64,QUJD"`:                                                       {"data:;base64,QUJD"},
		`"voice_sample":"data:text/plain;base64,QUJD"`:                                             {"data:text/plain;base64,QUJD"},
		`"voice_sample":"data:audio/wav;x=say it;base64,QUJD"`:                                     {"data:audio/wav;x=say it;base64,QUJD"},
		`"instructions":"data:audio/wav;base64,` + sound + `"`:                                     {"data:audio/wav;base64," + sound},
		`"negative_prompt":"data:audio/wav;base64,` + sound + `"`:                                  {"data:audio/wav;base64," + sound},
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
			if want := strings.HasPrefix(option, `"safety_identifier":"`) || strings.HasPrefix(option, `"voice_sample"`) && slices.Contains(samples, field.Text); field.Sample != want {
				t.Errorf("%.80s: a sample = %t", option, field.Sample)
			}
		}
		if !slices.Equal(got, want) || reason != "" {
			t.Errorf("%s: %q, want %q", option, got, want)
		}
	}
	form := &models.TranscriptionRequest{Options: models.FormOptions{"hotwords[]": {"Ada"}, "language_hint": {"en"}, "note": {"say it", "low"}, "hotwords[0][word]": {"Ben"}, "chunking_strategy[silence_duration_ms]": {"200"}, "x[123-45-6789]": {"1"}}}
	fields, _ := Transcription(form).read()
	var got []string
	for _, field := range fields[1:] {
		got = append(got, field.Text)
	}
	if !slices.Equal(got, []string{"Ben", "Ada", "say it", "x[123-45-6789]"}) {
		t.Errorf("a form: %q", got)
	}
	if fields[3].Set("sing it"); form.Options["note"][0] != "sing it" || form.Options["note"][1] != "low" {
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

// A rewrite goes into the place of its text, and the rest of an option keeps its bytes.
func TestARewriteKeepsTheRestOfAnOption(t *testing.T) {
	const option = `{ "size":"1024x1536", "n":1.50, "note" : "call \u0041da\nnow", "a list":[ "", {"deep":"write to Ben"}, "<Eda> \\ \"x\"" ] }`
	speech := &models.SpeechRequest{Input: "good day", Options: models.MediaOptions{"x": json.RawMessage(option)}}
	view := Speech(speech)
	chat, _ := view.ChatRequest(context.Background())
	var got []string
	for _, message := range chat.Messages[1:] {
		text, _ := models.ContentText(message.Content)
		got = append(got, text)
	}
	if want := []string{"call Ada\nnow", "a list", "write to Ben", `<Eda> \ "x"`}; !slices.Equal(got, want) {
		t.Fatalf("%q", got)
	}
	for i, text := range map[int]string{1: "call ***\nnow", 4: `"***" <y>`} {
		chat.Messages[i].Content = marshal(text)
	}
	if err := view.ApplyChecks(); err != nil {
		t.Fatal(err)
	}
	want := strings.NewReplacer(`"call \u0041da\nnow"`, `"call ***\nnow"`, `"<Eda> \\ \"x\""`, `"\"***\" <y>"`).Replace(option)
	if x := string(speech.Options["x"]); x != want {
		t.Errorf("written as %s, want %s", x, want)
	}
	chat.Messages[1].Content, chat.Messages[3].Content = marshal("no \"***\""), marshal("write to nobody at all")
	if err := view.ApplyChecks(); err != nil {
		t.Fatal(err)
	}
	want = strings.NewReplacer(`"call ***\nnow"`, `"no \"***\""`, `"write to Ben"`, `"write to nobody at all"`).Replace(want)
	if x := string(speech.Options["x"]); x != want {
		t.Errorf("written again as %s, want %s", x, want)
	}
	if chat.Messages[2].Content = marshal("***"); view.ApplyChecks() == nil {
		t.Error("a rewrite of a name is written")
	}
}

// The bytes of an option count once, also when a check reads a part of it for itself.
func TestTheBytesOfAnOptionCountOnce(t *testing.T) {
	sample := strings.Repeat("Ab1+", 400)
	for value, texts := range map[string]int64{
		`"` + sample + `"`:          1,
		`"` + sample + `\n1234"`:    2,
		`{"a name of words":"a b"}`: 2,
	} {
		want := int64(len(value))
		if value[0] == '{' {
			want = int64(len(`"a b"`)) // a name is not rewritten
		}
		all, empty, bytes := OptionTexts(models.MediaOptions{"voice_sample": json.RawMessage(value)})
		if all != texts || empty != 0 || bytes != want {
			t.Errorf("%.30s: %d texts, %d of them empty, with %d bytes, want %d with %d", value, all, empty, bytes, texts, want)
		}
	}
}

// The texts are the same with messages and without them.
func TestEachText(t *testing.T) {
	options := models.MediaOptions{
		"size": json.RawMessage(`"1024x1536"`), "x": json.RawMessage(`["say it", "", {"a name of words":[1,"low",{}]}]`),
		"instructions": json.RawMessage(`["", "a", {"b":"c"}]`), "sample": json.RawMessage(`"` + strings.Repeat("QUJD", 400) + `"`),
	}
	for name, make := range map[string]func() *Fields{
		"speech":  func() *Fields { return Speech(&models.SpeechRequest{Input: "good day", Options: options}) },
		"picture": func() *Fields { return Image(&models.ImageRequest{Prompt: "good day", Options: options}) },
	} {
		var each, messages []string
		if !make().EachText(func(role, text string) { each = append(each, role+": "+text) }) {
			t.Errorf("%s: no texts", name)
		}
		view := make()
		chat, _ := view.ChatRequest(context.Background())
		for _, message := range chat.Messages {
			text, _ := models.ContentText(message.Content)
			messages = append(messages, message.Role+": "+text)
		}
		slices.Sort(each)
		slices.Sort(messages)
		if !slices.Equal(each, messages) {
			t.Errorf("%s: %q, want %q", name, each, messages)
		}
		if all, empty, bytes := OptionTexts(options); all-empty != int64(len(each)-1) || empty != 1 || bytes < 1600 {
			t.Errorf("%s: %d texts, %d of them empty, with %d bytes, want %d and one more that is empty", name, all, empty, bytes, len(each)-1)
		}
		if view.EachText(func(string, string) {}) {
			t.Errorf("%s: its messages are not used", name)
		}
	}
}
