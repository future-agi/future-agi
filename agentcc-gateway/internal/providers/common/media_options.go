package common

import "github.com/futureagi/agentcc-gateway/internal/models"

// AzureHosts are the hosts of Azure's own OpenAI service (VendorAt).
var AzureHosts = []string{".openai.azure.com", ".cognitiveservices.azure.com", ".services.ai.azure.com"}

// azureMediaOptions are the options that Azure documents, as of 2026-12-26, beside the
// fields that the gateway knows.
var azureMediaOptions = map[models.MediaCall][]string{
	// https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/dall-e
	// https://learn.microsoft.com/en-us/azure/ai-foundry/openai/reference-preview-latest
	models.PictureCall:       {"background", "moderation", "output_compression", "output_format"},
	models.SpeechCall:        {"instructions", "stream_format"},
	models.TranscriptionCall: {"chunking_strategy", "include"},
}

// AzureMediaOptions are the options that call can have at baseURL when it is Azure's,
// through its own API or through the one with OpenAI's form. Another host gets none.
func AzureMediaOptions(baseURL string, call models.MediaCall) []string {
	if VendorAt(baseURL, "azure", AzureHosts...) == "" {
		return nil
	}
	return azureMediaOptions[call]
}
