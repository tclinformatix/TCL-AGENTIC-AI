from django.urls import path

from .views import (BOQExtractionCommitView, BOQExtractionDetailView,
                    BOQExtractionStatusView, BOQExtractionTargetsView)

app_name = 'boq_ingest'

urlpatterns = [
    # Polled while it reads; deliberately separate from the detail view so a
    # poll every second does not serialise forty rows each time.
    path('boq-extractions/<uuid:pk>/status/', BOQExtractionStatusView.as_view(),
         name='extraction-status'),
    path('boq-extractions/<uuid:pk>/', BOQExtractionDetailView.as_view(),
         name='extraction-detail'),
    # The BOQs these rows could go into. A read, so it is safe to call as
    # soon as the review table appears.
    path('boq-extractions/<uuid:pk>/targets/', BOQExtractionTargetsView.as_view(),
         name='extraction-targets'),
    path('boq-extractions/<uuid:pk>/commit/', BOQExtractionCommitView.as_view(),
         name='extraction-commit'),
]
