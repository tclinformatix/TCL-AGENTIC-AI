"""Serializers.

The list serializer deliberately omits messages. The sidebar shows titles and
timestamps; sending every thread's full transcript to render a list of names
would be the single heaviest query in the product, and it would get heavier
with use.
"""
from rest_framework import serializers

from .models import Attachment, Conversation, Message, PendingInteraction


class InteractionSerializer(serializers.ModelSerializer):
    """A card, as the browser needs it.

    ``payload`` is the half that was always meant to be seen. ``tool_name`` and
    ``arguments`` are the half that must not be, and their absence from
    ``fields`` is the mechanism -- so it is asserted in the tests rather than
    left to whoever next adds a field here.

    ``status`` comes from the row rather than from anything stored on the
    message, so reopening a thread shows a card that has been answered as
    answered. A stale "waiting for you" on something already done is how a user
    ends up clicking approve twice.
    """

    is_open = serializers.BooleanField(read_only=True)
    #: Whether the thing the card offered actually happened. ``status`` alone
    #: cannot say: a write that HRM refused settles as ``answered`` too, and a
    #: reopened thread rendered it as "Confirmed.".
    outcome = serializers.CharField(read_only=True)

    class Meta:
        model = PendingInteraction
        fields = [
            'id', 'kind', 'payload', 'status', 'chosen_option', 'is_open',
            'outcome', 'expires_at', 'created_at',
        ]
        read_only_fields = fields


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
    interactions = InteractionSerializer(many=True, read_only=True)

    class Meta:
        model = Message
        fields = [
            'id', 'role', 'content', 'status', 'created_at', 'completed_at',
            'attachments', 'error', 'blocks', 'interactions',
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


class InteractionResponseSerializer(serializers.Serializer):
    """What a click sends.

    Three fields, and the shortness of that list is the security property. There
    is no slot for a tool name, an employee, a date or an amount, so a response
    cannot name an action -- only pick one of the options it was offered. What
    runs is decided entirely by the stored row.

    ``values`` is free-form here and validated against the *card* in
    :func:`agent.interactions.validate_response`, which drops anything the card
    did not declare. Validating it here as well would mean keeping two
    descriptions of the same form in step, and the card is the one that was
    actually shown.
    """

    option_id = serializers.CharField(max_length=64)
    values = serializers.DictField(required=False)
    # Optional, because a client that does not send one still works -- it just
    # loses the protection against a double-click becoming a double-approval.
    # Bounded because it is stored in a unique-indexed column.
    idempotency_key = serializers.CharField(
        max_length=128, required=False, allow_blank=True,
    )
