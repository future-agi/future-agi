"""Per-user budgets for expensive harness upload and credential comparison actions."""

from rest_framework.throttling import UserRateThrottle


class HarnessBundleUploadThrottle(UserRateThrottle):
    scope = "harness_bundle_upload"
    rate = "6/min"


class HarnessSecretCompareThrottle(UserRateThrottle):
    scope = "harness_secret_compare"
    rate = "30/min"
