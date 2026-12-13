package models

// ErrTypeInsufficientQuota is the type of a budget block: HTTP 429 of the
// type OpenAI answers an exhausted quota with. A rate limit and the budget
// throttle (budget_throttled) stay ErrTypeRateLimit.
const ErrTypeInsufficientQuota = "insufficient_quota"
