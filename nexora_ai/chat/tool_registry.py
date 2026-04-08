import json
import logging
from leave_management.tools.definitions import LEAVE_TOOL_DEFINITIONS
from leave_management.tools.handlers import LeaveToolHandler
from common.tools.handlers import CommonToolHandler
from common.tools.definitions import COMMON_TOOL_DEFINITIONS

logger = logging.getLogger(__name__)

class ToolRegistry:
    def __init__(self, request):
        self._definitions = [
            *LEAVE_TOOL_DEFINITIONS,
            *COMMON_TOOL_DEFINITIONS,
        ]
        self._handlers = {
            **LeaveToolHandler(request).get_handlers(),
            **CommonToolHandler(request).get_handlers(),
        }

    @property
    def definitions(self) -> list:
        return self._definitions

    def dispatch(self, tool_name: str, args: dict) -> str:
        handler = self._handlers.get(tool_name)
        if not handler:
            return "Unknown tool."
        try:
            result = handler(args)
            serialized = result if isinstance(result, str) else json.dumps(result)
            return serialized
        except Exception as e:
            logger.error("Tool '%s' args=%s raised: %s", tool_name, args, e, exc_info=True)
            return f"Tool error: {str(e)}"
