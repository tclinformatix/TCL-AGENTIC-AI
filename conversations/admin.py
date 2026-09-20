"""Read-only admin.

Registered so an operator can find a conversation when someone reports a bad
answer. Deliberately not editable: nothing good comes of an administrator
rewriting what a user was told.
"""
from django.contrib import admin

from .models import AgentRun, Attachment, Conversation, Message


class ReadOnlyAdmin(admin.ModelAdmin):

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Conversation)
class ConversationAdmin(ReadOnlyAdmin):
    list_display = ('id', 'title', 'user_id', 'status', 'message_count', 'last_message_at')
    list_filter = ('status',)
    search_fields = ('id', 'title', 'user_id')
    date_hierarchy = 'last_message_at'


@admin.register(Message)
class MessageAdmin(ReadOnlyAdmin):
    list_display = ('id', 'conversation', 'role', 'status', 'created_at')
    list_filter = ('role', 'status')
    search_fields = ('id', 'conversation__id')


@admin.register(Attachment)
class AttachmentAdmin(ReadOnlyAdmin):
    list_display = ('id', 'original_name', 'content_type', 'size_bytes', 'extraction_status')
    list_filter = ('extraction_status', 'content_type')


@admin.register(AgentRun)
class AgentRunAdmin(ReadOnlyAdmin):
    list_display = ('id', 'conversation', 'status', 'step_count', 'started_at')
    list_filter = ('status',)
