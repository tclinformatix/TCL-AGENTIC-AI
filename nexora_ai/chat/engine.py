import json, os
from openai import OpenAI

MAX_ITERATIONS = 5

def build_messages(system_prompt: str, history: list, user_message: str) -> list:
    messages = [{"role": "system", "content": system_prompt}]
    for m in history:
        if m["role"] == "tool":
            messages.append({
                "role": "tool",
                "content": m["content"] or "",
                "tool_call_id": m["tool_call_id"] or "",
            })
        elif m["role"] == "assistant" and m.get("tool_calls"):
            messages.append({
                "role": "assistant",
                "content": m["content"] or "",
                "tool_calls": m["tool_calls"],
            })
        else:
            messages.append({"role": m["role"], "content": m["content"] or ""})
    messages.append({"role": "user", "content": user_message})
    return messages


def run_chat_loop(messages: list, tool_registry) -> tuple[str, list]:
    """
    Runs the LLM tool-calling loop.
    Returns (final_reply, intermediate_messages_to_save).
    intermediate_messages_to_save: list of dicts for DB — includes intermediate
    assistant tool_call requests and tool results (NOT the final assistant reply).
    """
    client = OpenAI(base_url=os.environ.get('OLLAMA_URL'), api_key='ollama')
    to_save = []

    for _ in range(MAX_ITERATIONS):
        resp = client.chat.completions.create(
            model=os.environ.get('OLLAMA_MODEL'),
            messages=messages,
            tools=tool_registry.definitions,
            stream=False,
        )
        choice = resp.choices[0]
        if choice.finish_reason != "tool_calls":
            return choice.message.content or "", to_save

        assistant_msg = choice.message
        tool_calls_data = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for tc in assistant_msg.tool_calls
        ]

        # Add to in-memory message chain
        messages.append({
            "role": "assistant",
            "content": assistant_msg.content or "",
            "tool_calls": tool_calls_data,
        })

        # Persist intermediate assistant message so history replay is valid
        to_save.append({
            "role": "assistant",
            "content": assistant_msg.content or "",
            "tool_call_id": "",
            "tool_calls": tool_calls_data,
        })

        for tc in assistant_msg.tool_calls:
            args = json.loads(tc.function.arguments)
            result = tool_registry.dispatch(tc.function.name, args)
            to_save.append({"role": "tool", "content": result, "tool_call_id": tc.id, "tool_calls": None})
            messages.append({"role": "tool", "content": result, "tool_call_id": tc.id})

    raise RuntimeError("Max iterations reached without final answer.")
