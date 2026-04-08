from common.utils.common_utils import CommonUtils

class CommonToolHandler:

    def __init__(self, request):
        self.request = request
        self.common_utils = CommonUtils(self.request)

    def get_handlers(self) -> dict:
        return {
            "fetch_current_date_time":self.common_utils.fetch_current_date_time
        }