from rest_framework import viewsets
from rest_framework import status as STATUS
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.utils.timezone import now
from system_manager.models import Session, Message
import os
from .tools import take_leave_tool_definition, dispatch_tool
from openai import OpenAI
from django.db import transaction

SYSTEM_PROMPT = os.environ.get('SYSTEM_PROMPT')


class ChatViewAPI(viewsets.ViewSet):

    @transaction.atomic
    @action(detail=False, methods=['POST'], url_path='chat', permission_classes=[IsAuthenticated])
    def chat(self, request):

        try:
            # user_id comes from the validated HRM JWT — cannot be spoofed by the caller.
            user_id      = str(request.user.id)
            user_message = request.data.get("user_message", "").strip()

            if not user_message:
                return Response({"error": "message is required."}, status=400)

            # The raw Bearer token is stored as request.auth by DRF/middleware
            # so tool functions can make authenticated calls on behalf of the user.
            token = request.auth or ''

            session, _ = Session.objects.get_or_create(
                user_id=user_id,
                date=now().date(),
            )

            history = list(
                session.messages.values("role", "content", "tool_call_id").order_by("created_at")
            )
            Message.objects.create(session=session, role="user", content=user_message)

            ollama_messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            for m in history:
                if m["role"] == "tool":
                    ollama_messages.append({
                        "role": "tool",
                        "content": m["content"] or "",
                        "tool_call_id": m["tool_call_id"] or "",
                    })
                else:
                    ollama_messages.append({
                        "role": m["role"],
                        "content": m["content"] or "",
                    })
            ollama_messages.append({"role": "user", "content": user_message})

            client = OpenAI(base_url=os.environ.get('OLLAMA_URL'), api_key='ollama')

            MAX_ITERATIONS = 5
            for _ in range(MAX_ITERATIONS):
                try:
                    resp = client.chat.completions.create(
                        model=os.environ.get('OLLAMA_MODEL'),
                        messages=ollama_messages,
                        tools=take_leave_tool_definition,
                        stream=False,
                    )
                except Exception as e:
                    return Response({"error": f"LLM error: {e}"}, status=502)

                choice = resp.choices[0]

                if choice.finish_reason != "tool_calls":
                    final_text = choice.message.content or ""
                    Message.objects.create(session=session, role="assistant", content=final_text)
                    return Response({"reply": final_text, "session_id": session.id})

                # Append assistant message with tool_calls to history
                assistant_message = choice.message
                ollama_messages.append({
                    "role": "assistant",
                    "content": assistant_message.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            }
                        }
                        for tc in assistant_message.tool_calls
                    ]
                })

                # Dispatch tool calls
                for tool_call in assistant_message.tool_calls:
                    import json
                    tool_name    = tool_call.function.name
                    args         = json.loads(tool_call.function.arguments)
                    tool_call_id = tool_call.id

                    result = dispatch_tool(tool_name, args, user_id, token=token)

                    Message.objects.create(
                        session=session,
                        role="tool",
                        content=result,
                        tool_call_id=tool_call_id,
                    )

                    ollama_messages.append({
                        "role": "tool",
                        "content": result,
                        "tool_call_id": tool_call_id,
                    })

            return Response({"error": "Max iterations reached."}, status=500)

        except Exception as e:
            return Response({'error': f'Error: {str(e)}'}, status=STATUS.HTTP_400_BAD_REQUEST)
