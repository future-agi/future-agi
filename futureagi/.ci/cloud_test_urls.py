"""Private CI URL configuration for exercising cloud routes without mode stubs."""

from django.urls import include, path

from tfc.urls import urlpatterns as tfc_urlpatterns

# ee.cloud.urls goes first, as tfc.urls mounts it on Cloud: Django takes the
# first match, so the cloud views of routes both apps serve under usage/
# (custom-billing/, v2/sandbox-entitlement/, ledger/v1/events/) answer, and
# the open app's views still answer every route ee.cloud does not serve.
urlpatterns = [
    path("usage/", include("ee.cloud.urls")),
    *tfc_urlpatterns,
]
