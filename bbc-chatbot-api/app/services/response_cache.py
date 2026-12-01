"""The Redis client the ban store and the login guard reach Redis through (_get_redis).

It held the chat's exact-match response cache until 1 Dec 2026, when the cache went: a reply taken from another
chat by the words alone answered #4007's "no" with another chat's correction prompt (app.api.chat)."""

import logging

logger = logging.getLogger(__name__)

_redis_client = None
_redis_checked = False


def _get_redis():
    """Lazy Redis connection — returns None if unavailable."""
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    try:
        from config.settings import settings
        if not settings.redis_url:
            logger.info("[CACHE] Redis not configured")
            return None
        import redis
        _redis_client = redis.from_url(settings.redis_url, decode_responses=True)
        _redis_client.ping()
        logger.info("[CACHE] Redis connected")
    except Exception as e:
        logger.warning(f"[CACHE] Redis unavailable: {e}")
        _redis_client = None
    return _redis_client
