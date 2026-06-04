"""Centralized error handling and logging."""
import functools
import logging
import traceback
from typing import Callable, Any

log = logging.getLogger(__name__)

def with_error_log(func: Callable) -> Callable:
    """Decorator for handlers to log errors uniformly."""
    if asyncio.iscoroutinefunction(func):
        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs) -> Any:
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                log.error(
                    f"Handler {func.__name__} failed: {type(e).__name__}: {e}",
                    exc_info=True
                )
                raise
        return async_wrapper
    else:
        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs) -> Any:
            try:
                return func(*args, **kwargs)
            except Exception as e:
                log.error(
                    f"Handler {func.__name__} failed: {type(e).__name__}: {e}",
                    exc_info=True
                )
                raise
        return sync_wrapper

class ErrorStats:
    """Track error statistics."""
    def __init__(self):
        self.error_count = 0
        self.error_types: dict[str, int] = {}
    
    def record(self, exception: Exception):
        """Record an error."""
        self.error_count += 1
        exc_type = type(exception).__name__
        self.error_types[exc_type] = self.error_types.get(exc_type, 0) + 1
    
    def get_stats(self) -> dict:
        """Get current error stats."""
        return {
            "total_errors": self.error_count,
            "error_types": self.error_types,
        }

_error_stats = ErrorStats()

def get_error_stats() -> dict:
    """Get global error statistics."""
    return _error_stats.get_stats()

import asyncio
