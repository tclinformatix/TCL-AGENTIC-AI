COMMON_TOOL_DEFINITIONS =[
    {
        "type": "function",
        "function": {
            "name": "fetch_current_date_time",
            "description": ("Retrieve the current date and time. "
                            "MUST be used to when user provides prompts which includes today, yesterday, tomorrow, day after tomorrow etc."
                            "IMPORTANT: If no date, day or year is specified assuming user is asking for current date or year or day."),
            "parameters": {}
        }
    },

]