"""Enhanced smart search with fuzzy matching, filters, and caching."""
import difflib
import logging
from typing import Optional
from cache_manager import _search_results_cache

log = logging.getLogger(__name__)

class SearchImprover:
    """Improve search with fuzzy matching and advanced filtering."""
    
    @staticmethod
    def fuzzy_score(query: str, text: str, threshold: float = 0.6) -> Optional[float]:
        """Calculate fuzzy match score (0-1). Returns None if below threshold."""
        ratio = difflib.SequenceMatcher(None, query.lower(), text.lower()).ratio()
        return ratio if ratio >= threshold else None
    
    @staticmethod
    def rank_results(results: list[dict], query: str) -> list[dict]:
        """Rank results by relevance score."""
        for result in results:
            text = result.get("text", "").lower()
            query_lower = query.lower()
            
            # Scoring: exact match > starts with > contains > fuzzy
            if text == query_lower:
                result["relevance_score"] = 100
            elif text.startswith(query_lower):
                result["relevance_score"] = 80
            elif query_lower in text:
                result["relevance_score"] = 60
            else:
                # Fuzzy score
                fuzzy = SearchImprover.fuzzy_score(query, text, threshold=0.6)
                result["relevance_score"] = int(fuzzy * 50) if fuzzy else 0
            
            # Boost recent items
            if result.get("created_at"):
                import time
                created = result["created_at"]
                if isinstance(created, str):
                    from datetime import datetime
                    try:
                        created_ts = datetime.fromisoformat(created).timestamp()
                    except Exception:
                        created_ts = 0
                else:
                    created_ts = created
                
                days_old = (time.time() - created_ts) / 86400
                recency_boost = max(0, 20 - days_old)  # -1 per day, min 0
                result["relevance_score"] += recency_boost
        
        return sorted(results, key=lambda x: x.get("relevance_score", 0), reverse=True)
    
    @staticmethod
    def filter_results(results: list[dict], filters: dict) -> list[dict]:
        """Apply filters: by_type, by_tags, by_done, by_archived."""
        filtered = results
        
        # Filter by type (rem/note/todo)
        if "by_type" in filters:
            types = filters["by_type"]
            filtered = [r for r in filtered if r.get("kind") in types]
        
        # Filter by tags (for notes)
        if "by_tags" in filters:
            tags = filters["by_tags"]
            filtered = [r for r in filtered if any(t in r.get("tags", []) for t in tags)]
        
        # Filter by completion (for todos)
        if "by_done" in filters:
            show_done = filters["by_done"]
            filtered = [r for r in filtered if r.get("done") == show_done]
        
        # Filter by archive status (for notes)
        if "exclude_archived" in filters and filters["exclude_archived"]:
            filtered = [r for r in filtered if not r.get("archived_at")]
        
        return filtered
    
    @staticmethod
    def cache_search_result(query: str, user_id: int, results: list[dict]) -> None:
        """Cache search results with 3-min TTL."""
        cache_key = f"search:{user_id}:{query}"
        _search_results_cache.set(cache_key, results, ttl=180)
    
    @staticmethod
    def get_cached_search(query: str, user_id: int) -> Optional[list[dict]]:
        """Get cached search results."""
        cache_key = f"search:{user_id}:{query}"
        return _search_results_cache.get(cache_key)
    
    @staticmethod
    def format_result(result: dict) -> str:
        """Format a single search result for display."""
        kind = result.get("kind", "?")
        icon_map = {
            "rem": "🔔",
            "note": "📝",
            "todo": "✅",
        }
        icon = icon_map.get(kind, "•")
        
        text = result.get("text", "")[:60]
        tags = result.get("tags", [])
        tag_str = " " + " ".join(f"#{t}" for t in tags) if tags else ""
        
        score = result.get("relevance_score", 0)
        score_bar = "▪" * min(5, int(score / 20))
        
        return f"{icon} {text}{tag_str}\n  {score_bar}"

# Helper function for quick filtering
def quick_filter(results: list[dict], query: str) -> list[dict]:
    """Quick filter + rank without advanced options."""
    improver = SearchImprover()
    ranked = improver.rank_results(results, query)
    return ranked[:30]  # Return top 30

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    
    # Test
    results = [
        {"kind": "note", "text": "Python tips", "created_at": "2026-06-04T10:00:00"},
        {"kind": "note", "text": "Python tutorial", "created_at": "2026-06-01T10:00:00"},
        {"kind": "todo", "text": "Learn Python", "done": False},
    ]
    
    improver = SearchImprover()
    ranked = improver.rank_results(results, "python")
    print("Ranked results:")
    for r in ranked:
        print(f"  {r['text']}: {r['relevance_score']}")
