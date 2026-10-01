from django.urls import path

from .views import (
    AttachmentFileView,
    AttachmentUploadView,
    ConversationDetailView,
    ConversationListCreateView,
    ConversationStreamView,
    InteractionRespondView,
    MessageCreateView,
)

app_name = 'conversations'

urlpatterns = [
    path('conversations/', ConversationListCreateView.as_view(), name='conversation-list'),
    path('conversations/<uuid:pk>/', ConversationDetailView.as_view(), name='conversation-detail'),
    # Streaming and non-streaming sit side by side: the browser uses the first,
    # and anything without a streaming reader (a script, a mobile client, a
    # health check) uses the second rather than having to parse SSE.
    path('conversations/<uuid:pk>/stream/', ConversationStreamView.as_view(), name='conversation-stream'),
    path('conversations/<uuid:pk>/messages/', MessageCreateView.as_view(), name='message-create'),
    # Answering a card the assistant raised. The only route by which this
    # service causes a record to change anywhere in Nexora -- see the view.
    path(
        'conversations/<uuid:pk>/interactions/<uuid:interaction_id>/respond/',
        InteractionRespondView.as_view(),
        name='interaction-respond',
    ),
    path('attachments/', AttachmentUploadView.as_view(), name='attachment-upload'),
    path('attachments/<uuid:pk>/file/', AttachmentFileView.as_view(), name='attachment-file'),
]
