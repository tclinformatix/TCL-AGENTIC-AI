from django.conf import settings
import requests
from django.utils.timezone import localtime,now

class CommonUtils:

    def __init__(self,request):
        self.request = request
        self.token = request.auth
        self.base_url = settings.HRM_BASE_URL
    
    def fetch_current_date_time(self,args=None):
        current_dt = localtime(now())

        return {
            "current_datetime": current_dt.isoformat(),
            "current_date": current_dt.strftime("%Y-%m-%d"),
            "current_time": current_dt.strftime("%I:%M:%S %p"),
            "day": current_dt.strftime("%A"),
            "timezone": str(current_dt.tzinfo)
        }


    def make_request(self, url_path: str, json: dict, method: str = "POST", timeout=10):
        method = method.upper()
        response = requests.request(
            method,
            f"{self.base_url}{url_path}",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            json=json,
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json()

    def make_request_with_files(self, url_path: str, data: dict, files: list, file_field: str = "documents", method: str = "POST", timeout=10):
        """Send multipart/form-data with one or more file attachments."""
        method = method.upper()
        multipart_files = [(file_field, (f.name, f, f.content_type)) for f in files]
        response = requests.request(
            method,
            f"{self.base_url}{url_path}",
            headers={"Authorization": f"Bearer {self.token}"},
            data=data,
            files=multipart_files,
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json()
    