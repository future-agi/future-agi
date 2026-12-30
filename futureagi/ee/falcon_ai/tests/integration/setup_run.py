import logging
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
logging.disable(logging.CRITICAL)
import django

django.setup()

# 1. Reset project
from tracer.models.trace import Trace, TraceErrorAnalysisStatus
from tracer.models.trace_error_analysis import TraceErrorAnalysis, TraceErrorDetail

pid = "a5b0c2b1-aa2a-49c1-b896-2fba4a9121b9"
Trace.objects.filter(project_id=pid).update(
    error_analysis_status=TraceErrorAnalysisStatus.PENDING
)
TraceErrorDetail.objects.filter(analysis__project_id=pid).delete()
TraceErrorAnalysis.objects.filter(project_id=pid).delete()
print("1. DB reset")

# 2. Clean old hidden conversations
from ee.falcon_ai.models import Conversation

Conversation.objects.filter(title__startswith="Auto-analysis").delete()
print("2. Old conversations cleaned")

print("READY")
