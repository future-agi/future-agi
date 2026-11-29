"""Private CI URL configuration for exercising cloud routes without mode stubs."""

from django.urls import include, path

from tfc.urls import urlpatterns as tfc_urlpatterns

urlpatterns = [
    *tfc_urlpatterns,
    path("usage/", include("ee.cloud.urls")),
]
