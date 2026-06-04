"""Simple cache manager with TTL for frequently-used data."""
import time
import logging
from typing import Any, Optional, Callable
from collections import defaultdict

log = logging.getLogger(__name__)

class CacheEntry:
    """Single cache entry with TTL."""
    def __init__(self, value: Any, ttl: int):
        self.value = value
        self.created_at = time.time()
        self.ttl = ttl
    
    def is_expired(self) -> bool:
        """Check if entry has expired."""
        return time.time() - self.created_at > self.ttl
    
    def get(self) -> Optional[Any]:
        """Get value if not expired."""
        if self.is_expired():
            return None
        return self.value

class CacheManager:
    """Simple TTL-based cache."""
    def __init__(self, default_ttl: int = 300):
        self._cache: dict[str, CacheEntry] = {}
        self.default_ttl = default_ttl
        self.hits = 0
        self.misses = 0
    
    def get(self, key: str) -> Optional[Any]:
        """Get value from cache."""
        if key not in self._cache:
            self.misses += 1
            return None
        
        value = self._cache[key].get()
        if value is None:
            del self._cache[key]
            self.misses += 1
            return None
        
        self.hits += 1
        return value
    
    def set(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        """Set value in cache."""
        ttl = ttl or self.default_ttl
        self._cache[key] = CacheEntry(value, ttl)
    
    def delete(self, key: str) -> None:
        """Delete from cache."""
        if key in self._cache:
            del self._cache[key]
    
    def clear(self) -> None:
        """Clear entire cache."""
        self._cache.clear()
    
    def cleanup_expired(self) -> int:
        """Remove expired entries. Returns count removed."""
        expired = [k for k, v in self._cache.items() if v.is_expired()]
        for k in expired:
            del self._cache[k]
        return len(expired)
    
    def get_stats(self) -> dict:
        """Get cache statistics."""
        self.cleanup_expired()
        total_requests = self.hits + self.misses
        hit_rate = (self.hits / total_requests * 100) if total_requests > 0 else 0
        
        return {
            "entries": len(self._cache),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate_percent": round(hit_rate, 2),
        }

# Global caches
_tags_cache = CacheManager(default_ttl=300)  # 5 min
_user_prefs_cache = CacheManager(default_ttl=600)  # 10 min
_search_results_cache = CacheManager(default_ttl=180)  # 3 min

def cache_tags_distribution(user_id: int, tags_dist: dict) -> None:
    """Cache user's tag distribution."""
    _tags_cache.set(f"tags:{user_id}", tags_dist, ttl=300)

def get_cached_tags(user_id: int) -> Optional[dict]:
    """Get cached tag distribution."""
    return _tags_cache.get(f"tags:{user_id}")

def cache_user_preferences(user_id: int, prefs: dict) -> None:
    """Cache user preferences (timezone, quiet hours, etc)."""
    _user_prefs_cache.set(f"prefs:{user_id}", prefs, ttl=600)

def get_cached_preferences(user_id: int) -> Optional[dict]:
    """Get cached user preferences."""
    return _user_prefs_cache.get(f"prefs:{user_id}")

def get_all_stats() -> dict:
    """Get statistics for all caches."""
    return {
        "tags": _tags_cache.get_stats(),
        "preferences": _user_prefs_cache.get_stats(),
        "search": _search_results_cache.get_stats(),
    }

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    
    # Test
    cache = CacheManager(ttl=2)
    cache.set("test", {"data": "value"})
    print(f"Get: {cache.get('test')}")
    print(f"Stats: {cache.get_stats()}")
