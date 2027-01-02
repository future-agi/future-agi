package models

// BillingPlatformFunded is the billing of a key the platform pays for itself,
// such as a key it mints for one of its own runs. The auth plugin writes it to
// the request as MetadataKeyBilling, only from the key's platform-set
// "billing" metadata, which only the platform sets.
const BillingPlatformFunded = "platform_funded"

// MetadataKeyBilling is the request metadata entry that carries a key's
// billing. Request metadata never sets it: every key_ name is dropped from it.
const MetadataKeyBilling = "key_billing"

// MetadataKeyPlatformBYOK is "true" for the key with which the platform runs an
// organization's work on that organization's provider keys. Only the auth plugin writes
// it: every key_ name is dropped from a request's own metadata.
const MetadataKeyPlatformBYOK = "key_auth_platform_byok"

// PlatformFunded reports whether rc's key is platform-funded. Its requests are
// logged with their real cost, as every request is, but are not counted in or
// refused by the org's gateway budgets, and are not held on or settled to the
// org's managed credit. The key's own USD cap still applies.
func PlatformFunded(rc *RequestContext) bool {
	return rc != nil && rc.Metadata[MetadataKeyBilling] == BillingPlatformFunded
}

// PlatformKey reports whether rc comes with one of the platform's own keys: of its
// services, of a run that it pays for, or the one with which it runs an
// organization's prompts and evaluations on that organization's provider keys. The
// platform counts and bills such work itself.
func PlatformKey(rc *RequestContext) bool {
	return rc.Metadata["key_type"] == "internal" || PlatformFunded(rc) ||
		rc.Metadata[MetadataKeyPlatformBYOK] == "true"
}

// HonouredKeyBilling returns the key billing values this build applies, in a
// new slice. GET /-/health reports it as platform_key_billing.
func HonouredKeyBilling() []string {
	return []string{BillingPlatformFunded}
}

// MetadataKeyBundleFundingSource records the active model-bundle funding lane
// set exclusively by gateway bundle admission (caller_metadata.go drops every
// caller-supplied "bundle_" key).
const MetadataKeyBundleFundingSource = "bundle_funding_source"

// MetadataKeyBundleZDR marks a request admitted under a ZDR model bundle path
// so gateway logs and traces enforce strict content-free redaction/omission.
const MetadataKeyBundleZDR = "bundle_zdr"

// BundleFunded reports whether rc is funded and settled by the model-bundle
// quota engine (oss_bundle, all_models_bundle, slow_lane_fallback, or
// bundle-managed paid_wallet), so the separate managed-credit wallet plugin
// must not double-reserve or double-bill the same request.
func BundleFunded(rc *RequestContext) bool {
	if rc == nil || rc.Metadata == nil {
		return false
	}
	switch rc.Metadata[MetadataKeyBundleFundingSource] {
	case "oss_bundle", "all_models_bundle", "slow_lane_fallback", "paid_wallet", "free_taste":
		return true
	default:
		return false
	}
}

// BundleZDR reports whether rc requires strict ZDR content-free logging.
func BundleZDR(rc *RequestContext) bool {
	if rc == nil {
		return false
	}
	if BundleFunded(rc) {
		return true
	}
	return rc.Metadata != nil && rc.Metadata[MetadataKeyBundleZDR] == "true"
}
