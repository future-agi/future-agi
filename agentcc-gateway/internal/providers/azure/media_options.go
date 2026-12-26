package azure

import "github.com/futureagi/agentcc-gateway/internal/models"

// mediaOptions are the fields of a picture or sound call that Azure's own pages name and
// the gateway has no field for, as of 2026-12-26.
var mediaOptions = map[models.MediaCall][]string{
	// https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/dall-e
	models.PictureCall: {"background", "output_compression", "output_format"},
	// https://learn.microsoft.com/en-us/azure/ai-foundry/openai/reference-preview-latest
	models.SpeechCall:        {"instructions", "stream_format"},
	models.TranscriptionCall: {"chunking_strategy"},
}

// MediaOptions names the options that call can carry on Azure's own hosts beyond the
// fields that the gateway knows. all is for an entry whose owner asks for it.
func (p *Provider) MediaOptions(call models.MediaCall) (documented []string, all bool) {
	if p.passUnknownOptions {
		return nil, true
	}
	if p.OutputLimitVendor() == "" {
		return nil, false
	}
	return mediaOptions[call], false
}
