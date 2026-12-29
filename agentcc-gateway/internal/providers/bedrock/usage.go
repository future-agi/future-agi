package bedrock

import "github.com/futureagi/agentcc-gateway/internal/models"

// toUsage counts every input token as a prompt token, with the cache reads and
// writes among them told apart, as bedrockUsage does for the Messages API.
func (u *converseUsage) toUsage() *models.Usage {
	if u == nil {
		return nil
	}
	read, write := max(0, u.CacheReadInputTokens), max(0, u.CacheWriteInputTokens)
	usage := models.NewUsage(models.AddTokenCount(u.InputTokens, read+write), u.OutputTokens)
	usage.PromptDetails.CachedTokens = read
	usage.PromptDetails.CacheWriteTokens = write
	for _, kept := range u.CacheDetails {
		if kept.TTL != "5m" && kept.TTL != "1h" {
			continue // cache_creation has no field for another lifetime (OpenAI's: 30m)
		}
		if usage.CacheCreation == nil {
			usage.CacheCreation = &models.CacheCreation{}
		}
		if kept.TTL == "1h" {
			usage.CacheCreation.OneHourTokens += max(0, kept.InputTokens)
		} else {
			usage.CacheCreation.FiveMinuteTokens += max(0, kept.InputTokens)
		}
	}
	usage.MergeDetails()
	return usage
}
