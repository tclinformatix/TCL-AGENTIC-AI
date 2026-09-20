"""One place that decides which Redis database this service uses.

The settings modules and ``celery.py`` both need the answer, and they run in
different processes at different times. When those two derived it separately,
HRM ended up with a worker on one database and a web app on another; the
symptom was tasks that were queued and never ran. So it is derived once, here.

Database allocation on the shared Redis instance -- keep this current, it is
the only written record:

    0   HRM      celery broker/result
    1   HRM      cache (production)
    2   ERP      celery broker/result, and HRM channel layers
    3   ERP      cache
    4   Nexora AI   development
    5   Nexora AI   production
    6   Nexora AI   test
    7   Nexora AI   true_test
    10-12  HRM   cache (development / test / true_test)

Nexora AI shares one database per environment between its cache and its Celery
broker, as HRM does. They hold different key prefixes and the volume here is
small; a separate database per role would buy nothing but two more numbers to
keep straight.
"""
import os

_DB_BY_ENVIRONMENT = {
    'development': '4',
    'production': '5',
    'test': '6',
    'true_test': '7',
}


def redis_db(environment=None):
    """The Redis database number for an environment, as a string."""
    environment = environment or os.environ.get('PROJECT_ENVIRONMENT')
    explicit = os.environ.get('REDIS_DB')
    if explicit:
        return str(explicit).strip()
    return _DB_BY_ENVIRONMENT.get(environment, '4')


def redis_url(db=None, environment=None):
    """A ``redis://`` URL for this environment's database.

    In production the Redis instance is on the app host, so production reaches
    it over loopback instead of back out across the public interface.
    """
    environment = environment or os.environ.get('PROJECT_ENVIRONMENT')
    password = os.environ.get('REDIS_SERVER_PASSWORD')
    port = os.environ.get('REDIS_SERVER_PORT', '6379')
    host = 'localhost' if environment == 'production' else os.environ.get('VPS_SERVER_IP')
    db = redis_db(environment) if db is None else db
    return f"redis://:{password}@{host}:{port}/{db}"
