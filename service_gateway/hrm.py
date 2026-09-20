"""The HRM client.

HRM is the origin of identity in this suite -- users, employees, companies,
leave, attendance, payroll. It is also the service whose availability this one
depends on absolutely: if HRM cannot validate a token, Nexora AI cannot serve
anyone.
"""
from .client import ServiceClient

SERVICE_NAME = 'hrm'

hrm = ServiceClient(
    service_name=SERVICE_NAME,
    base_url_setting='HRM_BASE_URL',
    pair_secret_setting='SERVICE_SECRET_NEXORA_AI_TO_HRM',
)
