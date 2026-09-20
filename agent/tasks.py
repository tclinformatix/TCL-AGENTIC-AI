"""Agent work that happens away from a request."""
import logging

from celery import shared_task

logger = logging.getLogger('nexora_ai.agent')


@shared_task(name='agent.tasks.run_agent_job')
def run_agent_job(conversation_id, message_id, token_handle):
    """Reserved for agent work that outlives a request.

    Not implemented: the agent loop does not exist yet. The signature is fixed
    now because of its third argument -- a *handle* from
    :mod:`authentication.token_vault`, never the token itself. Task arguments
    are written to the broker and to the result backend, and a JWT written
    there is a credential sitting in Redis with no expiry of its own.
    """
    raise NotImplementedError(
        "Agent jobs are not implemented yet. See agent/tools/registry.py for "
        "how abilities will be declared."
    )
