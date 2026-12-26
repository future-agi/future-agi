package server

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// optionsFor makes the options of a picture or sound call ready for p, before a check
// reads them. The gateway's own fields go out of them, as on chat. For a provider of
// another API all of them do, and leftOut names them.
func optionsFor(p providers.Provider, options models.MediaOptions, leftOut *[]string) models.MediaOptions {
	stripOwnFields(options)
	leaveOutRouting(options, leftOut)
	if !takesMediaOptions(p) {
		*leftOut = append(*leftOut, options.Names()...)
		return nil
	}
	return options
}

// formOptionsFor is optionsFor for a form.
func formOptionsFor(p providers.Provider, options models.FormOptions, leftOut *[]string) models.FormOptions {
	for name, values := range options {
		switch {
		case ownFormField.MatchString(name):
			delete(options, name)
		case strings.EqualFold(name, "metadata"):
			var kept []string
			for _, value := range values {
				own := models.MediaOptions{name: json.RawMessage(value)}
				if stripOwnFields(own); own[name] != nil {
					kept = append(kept, string(own[name]))
				}
			}
			if options[name] = kept; kept == nil {
				delete(options, name)
			}
		}
	}
	leaveOutRouting(options, leftOut)
	if !takesMediaOptions(p) {
		*leftOut = append(*leftOut, options.Names()...)
		return nil
	}
	return options
}

// routingFields tell the gateway which providers and models to use on chat. On these
// routes it does not read them, and no provider needs to know them. Nor does one know an
// extra_body: a client that sends it so has meant the fields in it.
var routingFields = []string{"extra_body", "models", "provider", "route", "plugins", "transforms", "preset", "fallbacks", "providerOptions", "provider_options", "caching"}

// leaveOutRouting takes the routing fields out of options, and names them in leftOut.
func leaveOutRouting[M ~map[string]V, V any](options M, leftOut *[]string) {
	for _, name := range slices.Sorted(maps.Keys(options)) {
		if slices.ContainsFunc(routingFields, func(field string) bool { return strings.EqualFold(field, optionOf(name)) }) {
			delete(options, name)
			*leftOut = append(*leftOut, name)
		}
	}
}

// ownFormField is a field of the gateway's own in a form, where a client writes one for
// each value: metadata[agent][run_id].
var ownFormField = regexp.MustCompile(`(?i)^(?:session_id$|metadata(?:\[(?:agent|omega)\]|\.(?:agent|omega)(?:$|[.\[])))`)

func stripOwnFields(options models.MediaOptions) {
	for name, value := range options {
		switch {
		case strings.EqualFold(name, "session_id"):
			delete(options, name)
		case strings.EqualFold(name, "metadata"):
			own := map[string]json.RawMessage{"metadata": value}
			stripAgentMetadata(&models.ChatCompletionRequest{Extra: own})
			if options[name] = own["metadata"]; own["metadata"] == nil {
				delete(options, name)
			}
		}
	}
}

func takesMediaOptions(p providers.Provider) bool {
	takes, ok := p.(interface{ TakesMediaOptions() bool })
	return ok && takes.TakesMediaOptions()
}

// sendWithOptions makes a picture or sound call with the options that the gateway does
// not know (names), where p takes them. They are left out, as all of them were before
// the gateway sent any, on Future AGI credits and for a provider of another API. A
// provider that refuses a field of the request is asked once more without the one option
// that it names, when it names one, and then without any. left is what the call did not
// carry, with leftOut (nameLeftOut).
func sendWithOptions[T any](rc *models.RequestContext, p providers.Provider, names, leftOut []string, call func(names []string) (T, error)) (answer T, left []string, err error) {
	sent := names
	if !takesMediaOptions(p) || credentialType(rc) == models.CredentialManaged {
		sent = nil
	}
	answer, err = call(sent)
	if refused, named := refusedRequest(err, sent); refused && named != "" {
		sent = slices.DeleteFunc(slices.Clone(sent), func(name string) bool { return optionOf(name) == named })
		answer, err = call(sent)
	}
	if refused, _ := refusedRequest(err, sent); refused && len(sent) > 0 {
		sent = nil
		answer, err = call(nil)
	}
	left = slices.Clone(leftOut)
	for _, name := range names {
		if !slices.Contains(sent, name) {
			left = append(left, name)
		}
	}
	nameLeftOut(rc, left)
	return answer, left, err
}

// nameLeftOut names what a call did not carry in x-agentcc-translation-drops, as a header
// can carry it.
func nameLeftOut(rc *models.RequestContext, names []string) {
	const most = 60 // about 4 KB
	readable := make([]string, 0, min(len(names), most)+1)
	for _, name := range names[:min(len(names), most)] {
		if !models.OptionName(name) {
			name = "a field with another name"
		}
		readable = append(readable, name)
	}
	if more := len(names) - most; more > 0 {
		readable = append(readable, fmt.Sprintf("%d more fields", more))
	}
	if len(readable) > 0 {
		rc.SetRouteDrops(readable)
	}
}

// optionOf is the option that name is a part of. A form has a field for each part, and a
// provider can name a place in an option: chunking_strategy[type], include[0].
func optionOf(name string) string {
	if end := strings.IndexAny(name, ".["); end > 0 {
		return name[:end]
	}
	return name
}

// refusedRequest reports whether err is a provider's refusal of a field of the request,
// and which option of names it is about, when it names one. Only such a refusal says that
// the request can be sent again: another one can be of what the caller wrote, or of the
// picture that came of it, and a provider can charge for each try.
func refusedRequest(err error, names []string) (refused bool, named string) {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return false, ""
	}
	status := apiErr.ProviderStatus
	if status == 0 {
		status = apiErr.UpstreamStatus
	}
	if status != http.StatusBadRequest && status != http.StatusUnprocessableEntity {
		return false, ""
	}
	text := cmp.Or(apiErr.ProviderText, apiErr.Message)
	isOption := func(name string) bool {
		return slices.ContainsFunc(names, func(sent string) bool { return optionOf(sent) == name })
	}
	// "moderation" can be the name of an option, and what refused a picture.
	other := namedField.ReplaceAllStringFunc(text, func(match string) string {
		if words := optionWord.FindAllString(match, 2); isOption(words[len(words)-1]) {
			return " "
		}
		return match
	})
	if aboutContent.MatchString(other) {
		return false, ""
	}
	if param := optionOf(apiErr.ProviderParam); isOption(param) {
		return true, param
	}
	aboutField := aboutAField.MatchString(text)
	for _, at := range optionWord.FindAllStringIndex(text, -1) {
		word := text[at[0]:at[1]]
		isQuoted := at[0] > 0 && strings.IndexByte("'\"`", text[at[0]-1]) >= 0 && at[1] < len(text) && strings.IndexByte("'\"`\\[.", text[at[1]]) >= 0
		if !isOption(word) || word == named || !aboutField && !isQuoted && !strings.Contains(word, "_") && !notTaken.MatchString(text[at[1]:]) {
			continue
		}
		if named != "" {
			return true, "" // two of them: which one is not said
		}
		named = word
	}
	return aboutField || named != "", named
}

var (
	optionWord = regexp.MustCompile(`[A-Za-z0-9_]+`)
	notTaken   = regexp.MustCompile(`(?i)^ (?:is|are) (?:not |un)(?:supported|recogni[sz]ed|permitted|known|accepted)`)
	// aboutAField is how providers say that they do not take a field.
	aboutAField = regexp.MustCompile(`(?i)(?:unknown|unrecognized|unsupported|unexpected|undefined|additional|extra|invalid)[ _](?:[\w'"-]+ ){0,2}(?:param|arg|field|propert|name|key|input|option)` +
		`|(?:parameter|argument|field|property|properties|input|option|key|name)s?\b[^.{}]{0,60}(?:not|n't) (?:be )?(?:supported|permitted|allowed|recogni[sz]ed|known|accepted|found|valid)|extra_forbidden`)
	// namedField is a name where an answer names a field: in quotation marks, or behind the
	// word for it.
	namedField = regexp.MustCompile("(?i)['\"`][a-z0-9_]+['\"`\\\\\\[.]|(?:(?:parameter|param|argument|field|property|name|key|input|option)s?:? |: )[a-z0-9_]+")
	// aboutContent is how they say that they do not take what the caller wrote, or what
	// came of it.
	aboutContent = regexp.MustCompile(`(?i)moderat|content[ _-]?(?:policy|filter|violation)|safety|guideline|violat|responsible[ _-]?ai|nsfw|harmful|prohibited|user_error`)
)

// transcriptionOptions is the fields of a transcription's form that the gateway does not
// know, and whether the caller asked for a stream. leftOut names the fields that go to no
// provider, files among them.
func transcriptionOptions(r *http.Request) (options models.FormOptions, stream bool, leftOut []string) {
	form := url.Values(r.MultipartForm.Value)
	known := []string{"file", "model", "language", "prompt", "response_format", "temperature", "timestamp_granularities[]"}
	for name, values := range form {
		same := func(other string) bool { return strings.EqualFold(name, other) }
		switch {
		case len(values) == 0 || name == "stream" || slices.Contains(known[1:], name):
		case same("stream") || slices.ContainsFunc(known, same) || !models.OptionName(name):
			leftOut = append(leftOut, name)
		default:
			if options == nil {
				options = models.FormOptions{}
			}
			options[name] = values
		}
	}
	for name := range r.MultipartForm.File {
		if name != "file" {
			leftOut = append(leftOut, name)
		}
	}
	slices.Sort(leftOut)
	return options, strings.EqualFold(form.Get("stream"), "true"), leftOut
}

// writeMediaEvents answers a request that asked for a stream with the events of a
// whole answer.
func writeMediaEvents(w http.ResponseWriter, events []map[string]any) {
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(http.StatusOK)
	for _, event := range events {
		data, err := json.Marshal(event)
		if err != nil {
			continue
		}
		fmt.Fprintf(w, "event: %s\ndata: %s\n\n", event["type"], data)
	}
}

// imageEvents is image_generation.completed for each picture of resp.
func imageEvents(resp *models.ImageResponse) []map[string]any {
	events := make([]map[string]any, 0, len(resp.Data))
	for i, picture := range resp.Data {
		event := map[string]any{}
		for _, name := range []string{"background", "output_format", "quality", "size"} {
			if value, ok := resp.Extra[name]; ok {
				event[name] = value
			}
		}
		event["type"], event["created_at"], event["b64_json"] = "image_generation.completed", resp.Created, picture.B64JSON
		if picture.B64JSON == "" {
			event["url"] = picture.URL
		}
		if i == len(resp.Data)-1 && resp.Usage != nil {
			event["usage"] = resp.Usage
		}
		events = append(events, event)
	}
	return events
}

// The fields of a transcript that its events carry, and those of a speaker's segment.
var (
	transcriptFields = []string{"text", "usage", "segments"}
	segmentFields    = []string{"id", "type", "speaker", "start", "end", "text"}
)

// transcriptEvents is the events of the transcript that req asked for: its segments when
// it names the speakers, else its text, and then the end. It is nil when the events would
// not carry all of the transcript, such as the times of its words, and for whisper, under
// any name, which has no stream: the vendor ignores stream there. Such a transcript is
// answered as it is.
func transcriptEvents(req *models.TranscriptionRequest, resp *models.TranscriptionResponse) []map[string]any {
	if strings.Contains(strings.ToLower(req.Model), "whisper") || req.ResponseFormat == "verbose_json" {
		return nil
	}
	var fields map[string]json.RawMessage
	var whole struct {
		Text     *string          `json:"text"`
		Segments []map[string]any `json:"segments"`
	}
	if json.Unmarshal(resp.Body, &fields) != nil || json.Unmarshal(resp.Body, &whole) != nil || whole.Text == nil || !onlyFields(fields, transcriptFields) {
		return nil
	}
	var events []map[string]any
	for _, segment := range whole.Segments {
		if _, named := segment["speaker"]; !named || !onlyFields(segment, segmentFields) {
			return nil
		}
		segment["type"] = "transcript.text.segment"
		events = append(events, segment)
	}
	if len(events) == 0 {
		events = append(events, map[string]any{"type": "transcript.text.delta", "delta": *whole.Text})
	}
	done := map[string]any{"type": "transcript.text.done", "text": *whole.Text}
	if usage, ok := fields["usage"]; ok {
		done["usage"] = usage
	}
	return append(events, done)
}

func onlyFields[V any](fields map[string]V, known []string) bool {
	for name := range fields {
		if !slices.Contains(known, name) {
			return false
		}
	}
	return true
}
