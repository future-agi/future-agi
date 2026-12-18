from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated

from model_hub.queries.tts_voices import create_custom_voice
from model_hub.serializers.tts_voices import TTSVoiceSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods


class TTSVoiceViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = TTSVoiceSerializer
    _gm = GeneralMethods()

    def get_queryset(self):
        return super().get_queryset().order_by("-created_at")

    def create(self, request, *args, **kwargs):
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            data = serializer.validated_data

            # The organization authentication resolved for the request; the
            # legacy User.organization FK can name one the user does not
            # work in.
            organization = getattr(request, "organization", None)
            if organization is None:
                return self._gm.forbidden_response("No organization for this request.")

            instance = create_custom_voice(
                organization=organization,
                name=data.get("name"),
                voice_id=data.get("voice_id"),
                provider=data.get("provider"),
                model=data.get("model", ""),
                description=data.get("description", ""),
                workspace=getattr(request, "workspace", None),
            )

            response_serializer = self.get_serializer(instance)
            return self._gm.success_response(response_serializer.data)
        except DjangoValidationError as e:
            return self._gm.bad_request(e.message if hasattr(e, "message") else str(e))
        except Exception as e:
            return self._gm.bad_request(str(e))

    def perform_destroy(self, instance):
        instance.delete()
