from common.utils.common_utils import CommonUtils

class LeaveToolHandler:

    def __init__(self, request):
        self.request = request
        self.common_utils = CommonUtils(self.request)

    def get_handlers(self) -> dict:
        return {
            "get_employee_leave_balance": self.get_employee_leave_balance,
            "get_company_leave_policies": self.get_company_leave_policies,
            "fetch_employee_leave_requests": self.fetch_employee_leave_requests,
            "employee_leave_request":self.employee_leave_request,
            "update_employee_leave_request":self.update_employee_leave_request,
            "cancel_employee_leave_request":self.cancel_employee_leave_request
        }
    
    def get_company_leave_policies(self, _args: dict):
        print("tool called for policies")
        url_path = '/api/hrm-agent/leave/company-leave-policies/'
        json = {"company_id":self.request.user.company_reference_id
            }
        return self.common_utils.make_request(url_path, json)

    def get_employee_leave_balance(self, args: dict):
        url_path = '/api/hrm-agent/leave/employee-leave-type/'
        json = {"year": args.get("year")}
        return self.common_utils.make_request(url_path, json)
    
    def fetch_employee_leave_requests(self, args: dict):
        url_path = '/api/hrm-agent/leave/fetch-employee-leave-requests/'
        return self.common_utils.make_request(url_path,{})
    
    def employee_leave_request(self, args: dict):
        """Create leave request for employee when employee creates on his own"""
        url_path = '/api/hrm-agent/leave/employee-leave-request/'
        data = {
            "leave_policy_id": args.get("leave_policy_id"),
            "leave_start_date": args.get("leave_start_date"),
            "leave_end_date": args.get("leave_end_date"),
            "leave_reason": args.get("leave_reason"),
        }
        documents = self.request.FILES.getlist("documents")
        if documents:
            return self.common_utils.make_request_with_files(url_path, data, documents)
        return self.common_utils.make_request(url_path, data)
    
    def update_employee_leave_request(self, args: dict):
        """Update leave request for employee when employee himself updates it"""
        url_path = '/api/hrm-agent/leave/update-employee-leave-request/'
        data = {
            "leave_request_id":args.get("leave_request_id"),
            "leave_policy_id": args.get("leave_policy_id"),
            "leave_start_date": args.get("leave_start_date"),
            "leave_end_date": args.get("leave_end_date"),
            "leave_reason": args.get("leave_reason"),
            "removed_docs": args.get("removed_docs", []),
        }
        documents = self.request.FILES.getlist("documents")
        if documents:
            return self.common_utils.make_request_with_files(url_path, data, documents,"PATCH")
        return self.common_utils.make_request(url_path, data,"PATCH")
    
    def cancel_employee_leave_request(self, args: dict):
        """Cancel leave request for employee when employee himself cancels it"""
        url_path = '/api/hrm-agent/leave/cancel-employee-leave-request/'
        data = {
            "leave_request_id":args.get("leave_request_id")
        }
        return self.common_utils.make_request(url_path, data,"DELETE")
