package models

import "strings"

// ContentMode is how much request content the gateway keeps (decision 21,
// plan section 6.13): full, metadata (no bodies or request headers) or none
// (gateway-owned metadata only).
type ContentMode string

const (
	ContentModeFull     ContentMode = "full"
	ContentModeMetadata ContentMode = "metadata"
	ContentModeNone     ContentMode = "none"
)

// Gateway log storage retention modes (OME-1480 / OME-1805).
const (
	LogStorageModeOff     = "off"
	LogStorageModeRaw     = "raw_050"
	LogStorageModeObserve = "observe_100"
)

// Where the winning content mode came from.
const (
	PrivacySourceOrg     = "org"
	PrivacySourceKey     = "key"
	PrivacySourceRequest = "request"
	PrivacySourceDefault = "default" // the global privacy.default_content_mode
)

// Privacy is a request's resolved content mode. The most restrictive of the
// org, key, request header and global default wins; Source names which one.
// Empty means it was not resolved, which consumers treat as full.
type Privacy struct {
	ContentMode           ContentMode
	Source                string
	GatewayLogStorageMode string
}

// LogStorageDisabled reports whether the request's resolved gateway log
// storage mode is "off" (ZDR passthrough).
func (p Privacy) LogStorageDisabled() bool {
	return strings.EqualFold(strings.TrimSpace(p.GatewayLogStorageMode), LogStorageModeOff)
}
