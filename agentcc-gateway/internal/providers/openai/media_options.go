package openai

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// mediaOptions are the fields of a picture or sound call that OpenAI's own pages name and
// the gateway has no field for, as of 2026-12-26. partial_images and stream are not among
// them: the gateway asks for the whole answer. Nor are svg, frame_count and
// frame_duration_ms: the recorded cost of a picture is that of one with this size and
// quality, and a second model or an animation costs more (server.pictureFormats).
var mediaOptions = map[models.MediaCall][]string{
	// https://developers.openai.com/api/reference/resources/images/methods/generate
	models.PictureCall: {"background", "complexity", "moderation", "output_compression", "output_format", "safety_identifier"},
	// https://platform.openai.com/docs/api-reference/audio/createSpeech
	models.SpeechCall: {"instructions", "stream_format"},
	// https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create
	// known_speaker_references is left out: it is more sound, and the recorded cost has the
	// length of the file alone. So is known_speaker_names, whose names belong to it.
	models.TranscriptionCall: {"chunking_strategy", "include", "keywords", "languages"},
}

// MediaOptions names the options that call can carry here beyond the fields that the
// gateway knows. Another host with OpenAI's API gets none: nobody says what it does with
// them, and it may refuse the call. all is for an entry whose owner asks for it.
func (p *Provider) MediaOptions(call models.MediaCall) (documented []string, all bool) {
	if p.passUnknownOptions {
		return nil, true
	}
	if p.OutputLimitVendor() == "" {
		return common.AzureMediaOptions(p.baseURL, call), false // its API with OpenAI's form
	}
	return mediaOptions[call], false
}
