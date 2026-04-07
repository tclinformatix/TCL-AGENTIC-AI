from rest_framework import viewsets
from rest_framework import status as STATUS
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.utils.timezone import now
from system_manager.models import Session, Message
from django.db import transaction
from .tool_registry import ToolRegistry
from .engine import build_messages, run_chat_loop
import os

SYSTEM_PROMPT = os.environ.get('SYSTEM_PROMPT')


MAX_MESSAGES_PER_SESSION = 50

class ChatViewAPI(viewsets.ViewSet):

    @transaction.atomic
    @action(detail=False, methods=['POST'], url_path='chat', permission_classes=[IsAuthenticated])
    def chat(self, request):
        user_id = str(request.user.id)
        user_company_id = str(request.user.company_reference_id)
        user_message = request.data.get("user_message", "").strip()
        new_chat     = request.data.get("new_chat", False)

        if not user_message:
            return Response({"error": "message is required."}, status=400)

        session = self._get_or_create_session(user_id, user_company_id,new_chat)

        msg_count = session.messages.count()
        if msg_count >= MAX_MESSAGES_PER_SESSION:
            return Response({
                "error": "This chat has reached its limit. Start a new chat.",
                "chat_limit_reached": True,
                "session_id": session.id,
            }, status=400)

        history = list(session.messages.values("role", "content", "tool_call_id", "tool_calls").order_by("created_at"))
        Message.objects.create(session=session, role="user", content=user_message)

        messages = build_messages(os.environ.get('SYSTEM_PROMPT'), history, user_message)
        tool_registry = ToolRegistry(request)

        try:
            reply, tool_messages = run_chat_loop(messages, tool_registry)
        except RuntimeError as e:
            return Response({"error": str(e)}, status=500)
        except Exception as e:
            return Response({"error": f"LLM error: {e}"}, status=502)

        for tm in tool_messages:
            Message.objects.create(
                session=session,
                role=tm["role"],
                content=tm["content"],
                tool_call_id=tm.get("tool_call_id", ""),
                tool_calls=tm.get("tool_calls"),
            )
        Message.objects.create(session=session, role="assistant", content=reply)

        return Response({"reply": reply, "session_id": session.id, "session_number": session.session_number})

    def _get_or_create_session(self, user_id: str, user_company_id: str,new_chat: bool):
        today = now().date()
        if new_chat:
            last = Session.objects.filter(user_id=user_id, company_id=user_company_id, date=today).order_by("-session_number").first()
            next_num = (last.session_number + 1) if last else 1
            return Session.objects.create(user_id=user_id, company_id=user_company_id, date=today, session_number=next_num)
        # get latest active session for today, else create one
        session = Session.objects.filter(user_id=user_id, company_id=user_company_id, date=today, is_active=True).order_by("-session_number").first()
        if not session:
            session = Session.objects.create(user_id=user_id, company_id=user_company_id, date=today, session_number=1)
        return session