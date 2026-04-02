import requests
from django.conf import settings

def take_leave():
    return "Leave Applied"


take_leave_tool_definition = [
    {
        "type": "function",        
        "function": {              
            "name": "take_leave",
            "description": "Apply leave",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False
            }
        }
    }
]

def dispatch_tool(tool_name: str, args: dict, user_id: int, token: str) -> str:
    # headers = {"Authorization": f"Bearer {erp_token}"}
    try:
        if tool_name == "take_leave":
            print("tool called - apply leave")
            # r = requests.post(
            #     f"{ERP_BASE}/api/leaves/apply/",
            #     json={**args, "user_id": erp_user_id},
            #     headers=headers, timeout=10,
            # )
            # r.raise_for_status()
            # return r.json().get("message", "Leave applied successfully.")
            leave_message = take_leave()
            return leave_message

        # if tool_name == "get_leave_balance":
        #     r = requests.get(
        #         f"{ERP_BASE}/api/leaves/balance/{erp_user_id}/",
        #         headers=headers, timeout=10,
        #     )
        #     r.raise_for_status()
        #     data = r.json()
        #     return f"Sick: {data['sick']}, Casual: {data['casual']}, Annual: {data['annual']}"

    except Exception as e:
        return f"Error: {str(e)}"

    return "Unknown tool."