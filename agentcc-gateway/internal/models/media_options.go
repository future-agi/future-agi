package models

import (
	"bytes"
	"encoding/json"
	"maps"
	"regexp"
	"slices"
	"strings"
)

// MediaCall is a kind of picture or sound call.
type MediaCall int

const (
	PictureCall MediaCall = iota
	SpeechCall
	TranscriptionCall
)

// MediaOptions are the fields of a picture or speech request that the gateway has no
// field for, by name, as the caller sent them (background, instructions). They go to a
// provider of the same API.
type MediaOptions map[string]json.RawMessage

// FormOptions are MediaOptions of a transcription, whose fields are a form's.
type FormOptions map[string][]string

// Names are the options' names, in order.
func (o MediaOptions) Names() []string { return slices.Sorted(maps.Keys(o)) }

// Names are the options' names, in order.
func (o FormOptions) Names() []string { return slices.Sorted(maps.Keys(o)) }

// Only is the options with these names.
func (o MediaOptions) Only(names []string) MediaOptions { return only(o, names) }

// Only is the options with these names.
func (o FormOptions) Only(names []string) FormOptions { return only(o, names) }

func only[M ~map[string]V, V any](options M, names []string) M {
	if len(names) == 0 {
		return nil
	}
	kept := make(M, len(names))
	for _, name := range names {
		kept[name] = options[name]
	}
	return kept
}

// OptionName reports whether name reads like the name of an option. No provider has one
// that does not, so a field with another name is not sent.
func OptionName(name string) bool { return optionName.MatchString(name) }

var optionName = regexp.MustCompile(`^[A-Za-z0-9_.\[\]-]{1,64}$`)

// takeMediaOptions is the fields of body beside known. stream is taken out: the gateway
// answers a stream itself, from the whole answer. leftOut names the fields that go to no
// provider.
func takeMediaOptions(body []byte, known ...string) (options MediaOptions, stream bool, leftOut []string) {
	if json.Unmarshal(body, &options) != nil {
		return nil, false, nil
	}
	for name, value := range options {
		same := func(other string) bool { return strings.EqualFold(name, other) }
		switch value = bytes.TrimSpace(value); {
		case name == "stream":
			stream = string(value) == "true"
			delete(options, name)
		case slices.ContainsFunc(known, same), string(value) == "null":
			delete(options, name)
		case same("stream"), !OptionName(name):
			delete(options, name)
			leftOut = append(leftOut, name)
		default:
			options[name] = oneValuePerName(value)
		}
	}
	slices.Sort(leftOut)
	return options, stream, leftOut
}

// oneValuePerName is value with one value for each name in its objects: the last one,
// which is the one that the checks read.
func oneValuePerName(value json.RawMessage) json.RawMessage {
	if value[0] != '{' && value[0] != '[' {
		return value
	}
	dec := json.NewDecoder(bytes.NewReader(value))
	dec.UseNumber()
	var read any
	if dec.Decode(&read) != nil {
		return value
	}
	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)
	if enc.Encode(read) != nil {
		return value
	}
	return bytes.TrimSpace(out.Bytes())
}

// withMediaOptions is the JSON object known with the options beside its own fields.
func withMediaOptions(known []byte, options MediaOptions) ([]byte, error) {
	if len(options) == 0 {
		return known, nil
	}
	fields := map[string]json.RawMessage{}
	for name, value := range options {
		fields[name] = value
	}
	if err := json.Unmarshal(known, &fields); err != nil {
		return nil, err
	}
	return json.Marshal(fields)
}

// UnmarshalJSON reads the request and keeps the options.
func (r *ImageRequest) UnmarshalJSON(body []byte) error {
	type plain ImageRequest
	if err := json.Unmarshal(body, (*plain)(r)); err != nil {
		return err
	}
	r.Options, r.Stream, r.LeftOut = takeMediaOptions(body, "model", "prompt", "n", "size", "quality", "response_format", "style", "user")
	if _, asked := r.Options["partial_images"]; asked { // pictures on the way are of a stream of the provider's
		delete(r.Options, "partial_images")
		r.LeftOut = append(r.LeftOut, "partial_images")
	}
	return nil
}

// MarshalJSON writes the request with its options.
func (r ImageRequest) MarshalJSON() ([]byte, error) {
	type plain ImageRequest
	known, err := json.Marshal(plain(r))
	if err != nil {
		return nil, err
	}
	return withMediaOptions(known, r.Options)
}

// UnmarshalJSON reads the request and keeps the options.
func (r *SpeechRequest) UnmarshalJSON(body []byte) error {
	type plain SpeechRequest
	if err := json.Unmarshal(body, (*plain)(r)); err != nil {
		return err
	}
	var stream bool
	if r.Options, stream, r.LeftOut = takeMediaOptions(body, "model", "input", "voice", "response_format", "speed"); stream {
		r.LeftOut = append(r.LeftOut, "stream") // speech has stream_format, and a route of its own
	}
	return nil
}

// MarshalJSON writes the request with its options.
func (r SpeechRequest) MarshalJSON() ([]byte, error) {
	type plain SpeechRequest
	known, err := json.Marshal(plain(r))
	if err != nil {
		return nil, err
	}
	return withMediaOptions(known, r.Options)
}
