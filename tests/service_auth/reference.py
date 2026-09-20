"""Independent reimplementations of how HRM and ERP verify a signature.

The point of this file is that it is *not* an import. If the tests verified
signatures using :mod:`authentication.signing`, they would prove only that the
module agrees with itself -- and a change to the scheme would sail through a
green suite and then fail in production against services that were never
changed.

So these two functions are transcribed by hand from the code that actually runs
on the other side:

* ``hrm_expected_signature`` mirrors ``ServiceAuthMixin.validate_service_request``
  in HRM's ``authentication/utils/service_auth.py``.
* ``erp_expected_signature`` mirrors ``ServiceAuthentication.authenticate`` in
  ERP's ``sync_consumer/authentication.py``.

They are byte-for-byte the same algorithm, which is the property under test. If
a change here has to be made to keep the suite green, that change must also be
made in HRM and ERP before it ships.
"""
import hashlib
import hmac


def hrm_expected_signature(secret, service_name, timestamp, body):
    """As HRM computes it."""
    message = f"{service_name}:{timestamp}:{body}"
    return hmac.new(
        secret.encode(),
        message.encode(),
        hashlib.sha256,
    ).hexdigest()


def erp_expected_signature(secret, service_name, timestamp, body):
    """As ERP computes it."""
    message = f"{service_name}:{timestamp}:{body}"
    return hmac.new(
        secret.encode(),
        message.encode(),
        hashlib.sha256,
    ).hexdigest()
