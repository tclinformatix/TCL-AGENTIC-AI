LEAVE_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "get_company_leave_policies",
            "description": ("Retrieve all leave policy types available in the company (e.g. Casual Leave, Medical Leave),"
            "MUST be called first before employee_leave_request to obtain the leave_policy_id required for submitting a leave request."),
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
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_employee_leave_requests",
            "description": ("Retrieve the latest 20 leave requests of an employee. "
                            "MUST be called when employee wants to know about his leave requests or when wants to update one of the leave requests. "),
            "parameters": {}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "employee_leave_request",
            "description": (
                "Create a leave request for an employee. Use this when an employee wants to apply for leave, "
                "specifying the leave type, duration, and reason. "
                "IMPORTANT: If the leave type is Medical Leave (or any health/sick-related leave), "
                "you MUST ask the user before calling this tool: "
                "'Would you like to attach any supporting documents (e.g. medical certificate)? "
                "If yes, please upload the file(s) along with your reply.' "
                "Only call this tool after the user has responded — either with files or confirmation that they have none."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "leave_policy_id": {
                        "type": "string",
                        "description": "The ID of the leave policy/type to apply for. Must be obtained from get_company_leave_policies before calling this tool."
                    },
                    "leave_start_date": {
                        "type": "string",
                        "description": "The start date of the leave in YYYY-MM-DD format (e.g. 2025-07-01)."
                    },
                    "leave_end_date": {
                        "type": "string",
                        "description": "The end date of the leave in YYYY-MM-DD format (e.g. 2025-07-05)."
                    },
                    "leave_reason": {
                        "type": "string",
                        "description": "The reason or description provided by the employee for taking leave."
                    }
                },
                "required": ["leave_policy_id", "leave_start_date", "leave_end_date", "leave_reason"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_employee_leave_request",
            "description": (
                "Update an existing leave request for an employee. Use this when an employee wants to modify "
                "a previously submitted leave request, such as changing the dates, leave type, or reason. "
                "MUST call fetch_employee_leave_requests first to obtain the leave_request_id. "
                "IMPORTANT: If the leave type is Medical Leave (or any health/sick-related leave), "
                "you MUST ask the user before calling this tool: "
                "'Would you like to attach or remove any supporting documents (e.g. medical certificate)? "
                "If yes, please upload new file(s) or specify which existing documents to remove.' "
                "Only call this tool after the user has responded — either with files, removal list, or confirmation that they have none."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "leave_request_id": {
                        "type": "string",
                        "description": "The ID of the existing leave request to update. Must be obtained from fetch_employee_leave_requests before calling this tool."
                    },
                    "leave_policy_id": {
                        "type": "string",
                        "description": "The ID of the leave policy/type. Must be obtained from get_company_leave_policies if changing the leave type."
                    },
                    "leave_start_date": {
                        "type": "string",
                        "description": "The updated start date of the leave in YYYY-MM-DD format (e.g. 2025-07-01)."
                    },
                    "leave_end_date": {
                        "type": "string",
                        "description": "The updated end date of the leave in YYYY-MM-DD format (e.g. 2025-07-05)."
                    },
                    "leave_reason": {
                        "type": "string",
                        "description": "The updated reason or description provided by the employee for taking leave."
                    },
                    "removed_docs": {
                        "type": "array",
                        "items": {
                            "type": "string"
                        },
                        "description": "List of document IDs or filenames to remove from the existing leave request. Pass an empty list if no documents need to be removed."
                    }
                },
                "required": ["leave_request_id", "leave_policy_id", "leave_start_date", "leave_end_date", "leave_reason"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_employee_leave_request",
            "description": (
                "Cancel an existing leave request for an employee. Use this when an employee wants to cancel "
                "a previously submitted leave request. "
                "MUST call fetch_employee_leave_requests first to obtain the leave_request_id of the request to cancel."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "leave_request_id": {
                        "type": "string",
                        "description": "The ID of the existing leave request to cancel. Must be obtained from fetch_employee_leave_requests before calling this tool."
                    }
                },
                "required": ["leave_request_id"],
                "additionalProperties": False
            }
        }
    }
]