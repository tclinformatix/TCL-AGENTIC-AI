from django.conf import settings
import requests

class CommonUtils:

    def __init__(self,request):
        self.request = request
        self.token = request.auth
        self.base_url = settings.HRM_BASE_URL

    def make_request(self,url_path: str,json: dict,args,timeout=10):
        response = requests.post(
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
    