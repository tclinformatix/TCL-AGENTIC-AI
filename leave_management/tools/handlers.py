from common.utils.common_utils import CommonUtils

class LeaveToolHandler:

    def __init__(self, request):
        self.request = request
        self.common_utils = CommonUtils(self.request)

    def get_handlers(self) -> dict:
        return {
            "get_employee_leave_balance": self.get_employee_leave_balance,
            "get_company_leave_policies": self.get_company_leave_policies,
        }
    
    def get_company_leave_policies(self, args: dict):
        url_path = '/api/hrm-agent/leave/company-leave-policies/'
        json = {"company_id":self.request.user.company_reference_id
            }
        return self.common_utils.make_request(url_path,json,args)

    def get_employee_leave_balance(self, args: dict):
        url_path = '/api/hrm-agent/leave/employee-leave-type/'
        json = {"year": args.get("year")
            }
        return self.common_utils.make_request(url_path,json,args)
