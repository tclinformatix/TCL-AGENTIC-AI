import requests
from django.conf import settings

HRM_BASE_URL = 'http://127.0.0.1:8000'
token = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ0b2tlbl90eXBlIjoiYWNjZXNzIiwiZXhwIjoxNzc4MTMzMzU2LCJpYXQiOjE3NzI5NDkzNTYsImp0aSI6IjhhNTU1MDczNWM3MzQwNGU5OGFhYzJkZjNlZjJjMWM2IiwidXNlcl9pZCI6ImJlNDVhMWNmLWY3YTUtNDgyYi1hZDMwLTc1OGYyM2ZiZjU2MCJ9.A6MAoFX82MSKo0t19oGmrGomdsSdkKpGEQMYzg5DKWc'
get_employee_leave_balance_tool_definition = [
    {
        "type": "function",
        "function": {
            "name": "get_employee_leave_balance",
            "description": "Retrieve the leave balance for the currently authenticated employee for a specific year, including total allocated, used, and remaining leave days for each leave type.",
            "parameters": {
                "type": "object",
                "properties": {
                    "year": {
                        "type": "integer",
                        "description": "The year for which to retrieve the leave balance (e.g., 2024). If no year is passed then take current running year."
                    }
                },
                "required": ["year"],
                "additionalProperties": False
            }
        }
    }
]

def dispatch_tool(tool_name, args) -> str:
    try:
        if tool_name == "get_employee_leave_balance":
            response = requests.post(
                f"{HRM_BASE_URL}/api/hrm-agent/leave/employee-leave-type/",
                headers={                                  
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json"
                },
                json={"year": args.get("year")},
                timeout=10,
            )
            return response.json()
        return "Unknown tool."
    except Exception as e:
        return f"Error: {str(e)}"