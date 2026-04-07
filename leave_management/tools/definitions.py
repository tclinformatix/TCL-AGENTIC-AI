LEAVE_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "get_company_leave_policies",
            "description": "Retrieve leave policies for the requested company",
            "parameters": {}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_employee_leave_balance",
            "description": "Retrieve leave balance for the authenticated employee for a specific year. If no year is passed then uses the current running year.",
            "parameters": {
                "type": "object",
                "properties": {
                    "year": {
                        "type": "integer",
                        "description": "Year to retrieve leave balance for (e.g. 2025). Defaults to current year."
                    }
                },
                "required": ["year"],
                "additionalProperties": False
            }
        }
    }
]