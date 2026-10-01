"""The chat API.

A handful of endpoints, and one of them is unusual enough to explain here.

``ConversationStreamView`` is an **async** Django view returning
``text/event-stream``. It stays open for the length of a model generation --
seconds, sometimes tens of seconds -- which under a synchronous server would
hold a worker hostage for every one of those seconds, and a handful of
simultaneous conversations would be an outage. Under ASGI the same wait costs
an idle coroutine. This is why the service is deployed under uvicorn and why
that is not a matter of taste.

Everything else is ordinary DRF.
"""
import hashlib
import json
import logging

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.http import FileResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from rest_framework import generics, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.models import NexoraUser
from authentication.profile_client import is_cached as profile_is_cached
from authentication.token_vault import store as vault_store

from agent.runtime import AgentRuntime
from authentication.permissions import (
    HasNexoraAIAccess,
    PermissionServiceUnavailable,
    user_has_ai_access,
)

from agent.tools.confirmed import execute_confirmed
from service_gateway.client import flatten_errors

from . import throttling, uploads
from .models import Attachment, Conversation, Message, PendingInteraction
from .serializers import (
    AttachmentSerializer,
    ConversationDetailSerializer,
    ConversationListSerializer,
    ConversationRenameSerializer,
    CreateMessageSerializer,
    InteractionResponseSerializer,
    MessageSerializer,
)
from .tasks import (
    extract_attachment_text,
    generate_conversation_title,
    warm_user_profile,
)

logger = logging.getLogger('nexora_ai.agent')


class ConversationListCreateView(generics.ListCreateAPIView):
    """The sidebar, and the "new chat" button.

    Listing is scoped to the caller in ``get_queryset`` rather than checked
    per object: a filter cannot be forgotten for one code path the way an
    object-level check can, and it means another user's thread is not merely
    refused but invisible.
    """

    permission_classes = [HasNexoraAIAccess]
    serializer_class = ConversationListSerializer

    def get_queryset(self):
        queryset = Conversation.objects.filter(user_id=self.request.user.id)
        if self.request.query_params.get('include_archived') != 'true':
            queryset = queryset.filter(status=Conversation.Status.ACTIVE)
        # Exactly the columns the sidebar renders. The summary and the
        # transcript are the two largest things on a conversation and neither
        # is shown in a list.
        return queryset.only(
            'id', 'title', 'title_source', 'status', 'created_at',
            'last_message_at', 'message_count',
        )

    def list(self, request, *args, **kwargs):
        # Opening the panel is the one moment in this feature with time to
        # spare -- the person still has to read this list and type something --
        # so it is where the identity lookup is paid for. By their first
        # message it is a cache hit and the generation waits on nothing.
        _warm_profile(request)
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        conversation = Conversation.objects.create(
            user_id=request.user.id,
            company_reference_id=request.user.company_reference_id,
            title=(request.data.get('title') or '').strip()[:160],
        )
        return Response(
            ConversationListSerializer(conversation).data,
            status=status.HTTP_201_CREATED,
        )


class ConversationDetailView(generics.RetrieveUpdateDestroyAPIView):
    """One thread: read it, rename it, or clear it from the sidebar.

    PUT is not offered. A conversation is mostly a record of what happened in
    it, and "replace this conversation with the one in the request body" is not
    a thing anyone means; PATCH with a title is.
    """

    permission_classes = [HasNexoraAIAccess]
    http_method_names = ['get', 'patch', 'delete', 'head', 'options']

    def get_serializer_class(self):
        # Reading a thread returns its transcript; renaming one must not, or
        # every rename would ship the whole conversation back to redraw a
        # single row of the sidebar.
        if self.request.method == 'PATCH':
            return ConversationRenameSerializer
        return ConversationDetailSerializer

    def get_queryset(self):
        queryset = Conversation.objects.filter(user_id=self.request.user.id)
        if self.request.method == 'PATCH':
            return queryset
        return queryset.prefetch_related('messages__attachments', 'messages__interactions')

    def perform_update(self, serializer):
        """Record that the name is now theirs, not the model's.

        A blank title is a reset rather than a rejection: it hands the thread
        back to the auto-namer, which is the only sensible reading of someone
        clearing the box, and it is re-queued here so the name comes back
        without waiting for another turn.
        """
        title = serializer.validated_data.get('title', '').strip()

        if title:
            serializer.save(
                title=title, title_source=Conversation.TitleSource.USER,
            )
            return

        conversation = serializer.save(
            title='', title_source=Conversation.TitleSource.AUTO,
        )
        _maybe_title(conversation)

    def perform_destroy(self, instance):
        # Archive rather than delete. A person clearing their sidebar has not
        # asked to destroy the record of what they were told, and an accidental
        # click should not be able to. Real deletion happens on retention.
        instance.status = Conversation.Status.ARCHIVED
        instance.save(update_fields=['status', 'updated_at'])


class ConversationScopedView(APIView):
    """Shared lookup for the two endpoints that add a turn."""

    permission_classes = [HasNexoraAIAccess]

    def get_conversation(self, request, pk):
        return get_object_or_404(Conversation, pk=pk, user_id=request.user.id)

    def build_user_message(self, request, conversation, serializer):
        """Persist the user's turn and bind any attachments to it."""
        message = Message.objects.create(
            conversation=conversation,
            role=Message.Role.USER,
            content=serializer.validated_data.get('content', '').strip(),
            status=Message.Status.COMPLETE,
        )

        attachment_ids = serializer.validated_data.get('attachment_ids') or []
        if attachment_ids:
            # Filtered by owner and conversation, not just by id: an id is
            # guessable enough that "attach someone else's upload to my
            # message" must not be expressible.
            Attachment.objects.filter(
                id__in=attachment_ids,
                conversation=conversation,
                uploaded_by_id=request.user.id,
                message__isnull=True,
            ).update(message=message)

        return message


class MessageCreateView(ConversationScopedView):
    """Send a message and wait for the whole reply.

    The non-streaming path. Slower to first word and therefore not what the
    browser uses, but it is the one anything scripted should call.
    """

    throttle_scope = 'nexora_ai_chat'

    def post(self, request, pk):
        conversation = self.get_conversation(request, pk)
        serializer = CreateMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_message = self.build_user_message(request, conversation, serializer)

        runtime = AgentRuntime(
            conversation=conversation,
            user=request.user,
            user_token=getattr(request.user, 'token', None),
        )

        # The runtime is async because the streaming view is; draining it here
        # is what lets both endpoints share one implementation rather than
        # keeping two copies of the generation logic in step.
        #
        # async_to_sync rather than asyncio.run, and the difference is not
        # stylistic: asyncio.run starts a bare event loop with no asgiref
        # context, so every sync_to_async database call inside the runtime runs
        # on an unrelated thread with its own connection -- outside this
        # request's transaction. async_to_sync routes those calls back to this
        # thread, where they belong.
        events = async_to_sync(_drain)(runtime, user_message)

        error = next((e for e in events if e['event'] == 'error'), None)
        if error:
            return Response(
                {'error': error['data']['message'], 'retryable': error['data']['retryable']},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        assistant = Message.objects.get(id=events[0]['data']['message_id'])
        _maybe_title(conversation)

        return Response({
            'user_message': MessageSerializer(user_message).data,
            'assistant_message': MessageSerializer(assistant).data,
        }, status=status.HTTP_201_CREATED)


async def _drain(runtime, user_message):
    return [event async for event in runtime.stream(user_message)]


@method_decorator(csrf_exempt, name='dispatch')
class ConversationStreamView(View):
    """Send a message and stream the reply token by token.

    POST rather than GET, so ``EventSource`` cannot be used on the browser side
    -- it sends no body and no ``Authorization`` header. The frontend reads the
    response with ``fetch`` and a stream reader instead, which it has to do
    anyway to carry the user's token.
    """

    async def post(self, request, pk):
        user = getattr(request, 'user', None)
        if not isinstance(user, NexoraUser) or not user.is_active or user.is_blocked:
            # A 401 rather than a 403 so the frontend's existing
            # refresh-and-retry path handles it.
            return JsonResponse({'error': 'Authentication required.'}, status=401)

        # The same gate the DRF endpoints apply, asked explicitly because this
        # view has no permission classes -- it is a plain async Django view.
        # Hiding the button in the frontend does not close this URL.
        try:
            allowed = await sync_to_async(user_has_ai_access)(user)
        except PermissionServiceUnavailable as exc:
            return JsonResponse({'error': str(exc.detail)}, status=exc.status_code)
        if not allowed:
            return JsonResponse(
                {'error': 'You do not have access to Nexora AI.'}, status=403
            )

        # Applied here for the same reason the access check above is: this is
        # a plain async view, so nothing applies it for us. It is also the view
        # the browser uses, which made `nexora_ai_chat` a ceiling on the
        # scripted path nobody calls and no ceiling at all on the real one.
        allowed, retry_after = await sync_to_async(throttling.check)(user.id)
        if not allowed:
            response = JsonResponse(
                {'error': (f'You are sending messages faster than the assistant '
                           f'can answer them. Please try again in '
                           f'{retry_after} seconds.'),
                 'retry_after': retry_after},
                status=429,
            )
            response['Retry-After'] = str(retry_after)
            return response

        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'error': 'Invalid JSON.'}, status=400)

        serializer = CreateMessageSerializer(data=payload)
        if not serializer.is_valid():
            return JsonResponse(serializer.errors, status=400)

        conversation = await self._get_conversation(pk, user.id)
        if conversation is None:
            return JsonResponse({'error': 'Conversation not found.'}, status=404)

        user_message = await self._create_user_message(conversation, user, serializer)

        runtime = AgentRuntime(
            conversation=conversation,
            user=user,
            user_token=getattr(user, 'token', None),
        )

        response = StreamingHttpResponse(
            self._events(runtime, conversation, user_message),
            content_type='text/event-stream',
        )
        # Without this nginx buffers the whole response and delivers it at the
        # end, which turns a streaming UI back into a spinner -- and looks like
        # an application bug rather than a proxy setting.
        response['X-Accel-Buffering'] = 'no'
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Nexora-Conversation'] = str(conversation.id)
        response['X-Nexora-Message'] = str(user_message.id)
        return response

    @sync_to_async
    def _get_conversation(self, pk, user_id):
        # Filtered by owner, so another user's conversation is not found rather
        # than refused -- a 404 does not confirm that the id exists.
        return Conversation.objects.filter(pk=pk, user_id=user_id).first()

    @sync_to_async
    def _create_user_message(self, conversation, user, serializer):
        message = Message.objects.create(
            conversation=conversation,
            role=Message.Role.USER,
            content=serializer.validated_data.get('content', '').strip(),
            status=Message.Status.COMPLETE,
        )
        attachment_ids = serializer.validated_data.get('attachment_ids') or []
        if attachment_ids:
            # By owner and conversation, not just by id: "attach someone else's
            # upload to my message" must not be expressible.
            Attachment.objects.filter(
                id__in=attachment_ids,
                conversation=conversation,
                uploaded_by_id=user.id,
                message__isnull=True,
            ).update(message=message)
        return message

    async def _events(self, runtime, conversation, user_message):
        # The id of the user's own turn goes out first, so the browser can
        # reconcile its optimistic bubble with the stored row before any of the
        # reply arrives.
        yield _sse('user_message', {'message_id': str(user_message.id)})

        try:
            async for event in runtime.stream(user_message):
                yield _sse(event['event'], event['data'])
        except Exception:
            logger.exception("Stream failed for conversation %s", conversation.id)
            yield _sse('error', {
                'message': 'The connection to the assistant was lost.',
                'retryable': True,
            })
            return

        await sync_to_async(_maybe_title)(conversation)


@method_decorator(csrf_exempt, name='dispatch')
class InteractionRespondView(View):
    """Answer a card the assistant raised.

    The only route in this service by which a record anywhere in Nexora can
    change, and the shape of it is the point: what the browser sends is an
    option id and some declared field values. It cannot name a tool, an
    employee, a date or an amount, because there is no field for any of those.
    What runs comes from the stored ``PendingInteraction`` row, which holds the
    arguments the executor validated when the card was built.

    An async Django ``View`` rather than DRF, for the same reason as
    ``ConversationStreamView``: the reply is streamed, and DRF 3.17 dispatches
    synchronously, so an async generator inside an ``APIView`` only appears to
    work.

    Ordering is deliberate and worth reading once, because it is what makes a
    dropped connection survivable:

    1. Run the action.
    2. Settle the row -- **before** any narration.
    3. Then narrate.

    If the reader disappears between 2 and 3 the write is still recorded as
    answered, so the card does not come back live and invite a second click on
    an action that already happened. The user loses a sentence, not their leave
    balance.
    """

    async def post(self, request, pk, interaction_id):
        user = getattr(request, 'user', None)
        if not isinstance(user, NexoraUser) or not user.is_active or user.is_blocked:
            return JsonResponse({'error': 'Authentication required.'}, status=401)

        try:
            allowed = await sync_to_async(user_has_ai_access)(user)
        except PermissionServiceUnavailable as exc:
            return JsonResponse({'error': str(exc.detail)}, status=exc.status_code)
        if not allowed:
            return JsonResponse(
                {'error': 'You do not have access to Nexora AI.'}, status=403
            )

        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'error': 'Invalid JSON.'}, status=400)

        serializer = InteractionResponseSerializer(data=payload)
        if not serializer.is_valid():
            # Under ``error`` like every other refusal here: the browser reads
            # that one key, and a bare field dict reached the user as "That
            # could not be completed (400)".
            return JsonResponse(
                {'error': flatten_errors(serializer.errors)
                          or 'That response could not be read.',
                 'fields': serializer.errors},
                status=400,
            )

        conversation = await self._get_conversation(pk, user.id)
        if conversation is None:
            return JsonResponse({'error': 'Conversation not found.'}, status=404)

        # Filtered by owner *and* conversation. Somebody else's card is not
        # found rather than refused -- a 403 would confirm the id exists.
        interaction = await self._get_interaction(
            interaction_id, conversation, user.id,
        )
        if interaction is None:
            return JsonResponse({'error': 'Interaction not found.'}, status=404)

        key = (serializer.validated_data.get('idempotency_key') or '').strip()
        replay = await self._replay(key, interaction) if key else None
        if replay is not None:
            # The same click arriving twice: a double tap, a retry after a
            # dropped connection, a refresh mid-write. Answered from the row.
            # Doing anything else here means approving the same leave twice,
            # which is precisely what `ServiceClient` refuses to risk by not
            # retrying POSTs.
            return JsonResponse(replay, status=200)

        outcome = await sync_to_async(execute_confirmed)(
            interaction,
            user,
            getattr(user, 'token', None),
            serializer.validated_data['option_id'],
            serializer.validated_data.get('values'),
        )

        if outcome.status == PendingInteraction.Status.PENDING:
            # The answer did not fit the question -- a required field left
            # empty, an option that was not offered. The card stays live so it
            # can be answered properly, and nothing is narrated.
            return JsonResponse({'error': outcome.message}, status=400)

        await self._settle(interaction, outcome, key)

        runtime = AgentRuntime(
            conversation=conversation,
            user=user,
            user_token=getattr(user, 'token', None),
        )

        response = StreamingHttpResponse(
            self._events(runtime, conversation, outcome),
            content_type='text/event-stream',
        )
        response['X-Accel-Buffering'] = 'no'
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Nexora-Conversation'] = str(conversation.id)
        return response

    @sync_to_async
    def _get_conversation(self, pk, user_id):
        return Conversation.objects.filter(pk=pk, user_id=user_id).first()

    @sync_to_async
    def _get_interaction(self, interaction_id, conversation, user_id):
        return PendingInteraction.objects.filter(
            pk=interaction_id, conversation=conversation, user_id=user_id,
        ).first()

    @sync_to_async
    def _replay(self, key, interaction):
        """The stored answer for a key already used, or ``None``.

        Matched on the key alone, not on the key and the card: a client that
        reuses a key across two different cards has a bug, and the safe reading
        of an ambiguous replay is "do not write again".
        """
        previous = PendingInteraction.objects.filter(idempotency_key=key).first()
        if previous is None:
            return None
        return {
            'interaction_id': str(previous.id),
            'status': previous.status,
            'replayed': True,
            'result': previous.result,
        }

    @sync_to_async
    def _settle(self, interaction, outcome, key):
        if key:
            interaction.idempotency_key = key
            interaction.save(update_fields=['idempotency_key'])
        interaction.settle(
            outcome.status,
            option=outcome.option_id,
            result=outcome.result.to_log() if outcome.result else None,
        )

    async def _events(self, runtime, conversation, outcome):
        try:
            async for event in runtime.stream_outcome(outcome):
                yield _sse(event['event'], event['data'])
        except Exception:
            logger.exception(
                "Failed to report a confirmed outcome in %s", conversation.id
            )
            # The action itself already succeeded or failed on its own terms and
            # the row already says which. This frame is about the reply, so it
            # carries the Python-written sentence rather than a bare error --
            # the user needs to know what happened to their leave, not that a
            # stream broke.
            yield _sse('error', {
                'message': outcome.message,
                'retryable': False,
            })


def _sse(event, data):
    """One SSE frame.

    ``json.dumps`` on one line matters: a raw newline inside the data field
    would terminate the frame early and the browser would receive half an
    event.
    """
    return f'event: {event}\ndata: {json.dumps(data)}\n\n'


def _warm_profile(request):
    """Queue the identity lookup for this caller, if it is not already cached.

    Cheap to ask: a cache read, and nothing at all when the answer is already
    there -- which it is for all but the first request of a six-hour window. A
    broker that is down costs a log line, not a failed page: the runtime will
    fetch the profile inline instead.
    """
    user = getattr(request, 'user', None)
    token = getattr(user, 'token', None)
    if not user or not token or profile_is_cached(user):
        return
    try:
        handle = vault_store(token)
        if handle:
            warm_user_profile.delay(str(user.id), handle)
    except Exception:
        logger.warning(
            "Could not queue the profile lookup for %s", user.id, exc_info=True
        )


def _maybe_title(conversation):
    """Name an untitled thread, once, in the background.

    Off the request path deliberately: naming costs another model call, and
    nobody should wait for a sidebar label.
    """
    if conversation.title or conversation.title_source == Conversation.TitleSource.USER:
        return
    try:
        generate_conversation_title.delay(str(conversation.id))
    except Exception:
        logger.warning("Could not queue titling for %s", conversation.id, exc_info=True)


class AttachmentUploadView(APIView):
    """Accept one file.

    Uploaded before the message is sent, so the user can attach while still
    typing; the attachment is bound to a message when they send it.
    """

    permission_classes = [HasNexoraAIAccess]
    parser_classes = [MultiPartParser, FormParser]
    throttle_scope = 'nexora_ai_upload'

    def post(self, request):
        upload = request.FILES.get('file')
        conversation_id = request.data.get('conversation_id')

        if not upload:
            return Response({'error': 'No file was sent.'}, status=status.HTTP_400_BAD_REQUEST)
        if not conversation_id:
            return Response(
                {'error': 'conversation_id is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        conversation = get_object_or_404(
            Conversation, pk=conversation_id, user_id=request.user.id
        )

        if upload.size > settings.MAX_UPLOAD_BYTES:
            limit_mb = settings.MAX_UPLOAD_BYTES // (1024 * 1024)
            return Response(
                {'error': f'Files must be under {limit_mb} MB.'},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        # What the file is, read from the file. The browser's Content-Type and
        # the file name are both the sender's own claim -- see `uploads`.
        try:
            content_type = uploads.identify(upload)
        except uploads.Rejected as refused:
            return Response(
                {'error': refused.message},
                status=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            )
        # Still an allowlist, on top of that: a deployment can narrow what it
        # takes, and a kind this service learns to recognise is not accepted
        # anywhere until it is named there.
        if content_type not in settings.ALLOWED_UPLOAD_TYPES:
            return Response(
                {'error': 'That kind of file is not supported.'},
                status=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            )

        pending = Attachment.objects.filter(
            conversation=conversation, message__isnull=True,
        ).count()
        if pending >= settings.MAX_ATTACHMENTS_PER_MESSAGE:
            return Response(
                {'error': f'Up to {settings.MAX_ATTACHMENTS_PER_MESSAGE} files per message.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        digest = hashlib.sha256()
        for piece in upload.chunks():
            digest.update(piece)
        upload.seek(0)

        attachment = Attachment.objects.create(
            conversation=conversation,
            uploaded_by_id=request.user.id,
            file=upload,
            # Truncated, never used as a path -- see attachment_upload_path.
            original_name=uploads.safe_name(upload.name),
            content_type=content_type,
            size_bytes=upload.size,
            checksum=digest.hexdigest(),
        )

        try:
            extract_attachment_text.delay(str(attachment.id))
        except Exception:
            logger.warning(
                "Could not queue extraction for %s", attachment.id, exc_info=True
            )

        return Response(
            AttachmentSerializer(attachment).data, status=status.HTTP_201_CREATED
        )


class AttachmentFileView(APIView):
    """Hand a file back to the person who attached it.

    The chip in the transcript opens it: a file somebody sent is theirs to
    look at again, and "what did I upload?" should not need the original.

    Owner only, and answered as 404 for anyone else -- the same reply as for
    an id that does not exist, so the endpoint does not confirm which ids are
    real.

    Always sent as a download (``Content-Disposition: attachment``) with
    ``nosniff``, never inline: these are bytes a user uploaded, and this
    origin holds an API, so nothing here should be rendered by a browser that
    navigated to it. The app decides what it can preview and does so from the
    bytes, in its own page.
    """

    permission_classes = [HasNexoraAIAccess]

    def get(self, request, pk):
        attachment = get_object_or_404(
            Attachment, pk=pk, conversation__user_id=request.user.id,
        )
        try:
            handle = attachment.file.open('rb')
        except (FileNotFoundError, ValueError):
            # The row outlived its file -- retention, or a storage that was
            # cleared. Said plainly rather than as a 500.
            return Response(
                {'error': 'This file is no longer stored.'},
                status=status.HTTP_410_GONE,
            )

        response = FileResponse(
            handle, as_attachment=True, filename=attachment.original_name,
            content_type=attachment.content_type or 'application/octet-stream',
        )
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        return response
