"""The ERP client.

ERP holds accounting, procurement, inventory and project data. Unlike HRM it is
not on the critical path for authentication, so an ERP outage should degrade
the agent's answers -- not stop it answering.
"""
from .client import ServiceClient

SERVICE_NAME = 'erp'

erp = ServiceClient(
    service_name=SERVICE_NAME,
    base_url_setting='ERP_BASE_URL',
    pair_secret_setting='SERVICE_SECRET_NEXORA_AI_TO_ERP',
)
