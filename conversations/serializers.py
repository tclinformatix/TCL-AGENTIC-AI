"""Serializers.

The list serializer deliberately omits messages. The sidebar shows titles and
timestamps; sending every thread's full transcript to render a list of names
would be the single heaviest query in the product, and it would get heavier
with use.
"""
from rest_framework import serializers

from .models import Attachment, Conversation, Message


class AttachmentSerializer(serializers.ModelSerializer):

    class Meta:
        model = Attachment
        fields = [
            'id', 'original_name', 'content_type', 'size_bytes',
            'extraction_status', 'created_at',
        ]
        read_only_fields = fields


class MessageSerializer(serializers.ModelSerializer):

    attachments = AttachmentSerializer(many=True, read_only=True)

    class Meta:
        model = Message
        fields = [
            'id', 'role', 'content', 'status', 'created_at', 'completed_at',
            'attachments', 'error',
        ]
        read_only_fields = fields


class ConversationListSerializer(serializers.ModelSerializer):
    """One row of the sidebar."""

    class Meta:
        model = Conversation
        fields = [
            'id', 'title', 'title_source', 'status', 'created_at',
            'last_message_at', 'message_count',
        ]
        read_only_fields = fields


class ConversationDetailSerializer(serializers.ModelSerializer):
    """One thread, with its messages."""

    messages = MessageSerializer(many=True, read_only=True)

    class Meta:
        model = Conversation
        fields = [
            'id', 'title', 'title_source', 'status', 'created_at',
            'last_message_at', 'message_count', 'messages',
        ]
        read_only_fields = fields


class ConversationRenameSerializer(serializers.ModelSerializer):
    """Renaming a thread. The only field of a conversation a user may write.

    Everything else about a conversation is a fact about what happened in it --
    when it was last used, how many turns it holds, how far its summary
    reaches -- and none of those are anyone's to edit. Listing ``title`` as the
    sole writable field is what makes that true by construction rather than by
    remembering to check.
    """

    title = serializers.CharField(
        max_length=160, allow_blank=True, trim_whitespace=True,
    )

    class Meta:
        model = Conversation
        fields = [
            'id', 'title', 'title_source', 'status', 'created_at',
            'last_message_at', 'message_count',
        ]
        read_only_fields = [f for f in fields if f != 'title']

    def validate_title(self, value):
        """One line, however it was pasted in.

        A title arrives from a text input and ends up in a narrow sidebar row;
        a pasted paragraph or an embedded newline would break the list layout
        rather than name anything.
        """
        return ' '.join(value.split())


class CreateMessageSerializer(serializers.Serializer):
    """What the browser sends to say something."""

    content = serializers.CharField(max_length=32000, allow_blank=True)
    attachment_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=True,
    )

    def validate(self, attrs):
        # A turn has to carry something. An empty message with no files would
        # produce a reply to nothing, which costs a generation and helps no one.
        if not attrs.get('content', '').strip() and not attrs.get('attachment_ids'):
            raise serializers.ValidationError(
                'Send some text or at least one attachment.'
            )
        return attrs
