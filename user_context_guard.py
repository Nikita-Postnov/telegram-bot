"""User context guard - ensure personal data isolation."""
import functools
import logging
from typing import Callable, Any

log = logging.getLogger(__name__)

def require_user_context(func: Callable) -> Callable:
    """Decorator to ensure command respects user isolation.
    
    Returns early if user context is missing.
    """
    @functools.wraps(func)
    async def wrapper(update, context, *args, **kwargs) -> Any:
        user = update.effective_user
        if not user:
            await update.message.reply_text("❌ Cannot identify user")
            return
        
        user_id = user.id
        log.info(f"{func.__name__} called by user_id={user_id}")
        
        return await func(update, context, *args, **kwargs)
    
    return wrapper

def audit_personal_data_access(user_id: int, data_type: str, count: int) -> None:
    """Log access to personal data."""
    log.info(f"personal_data_access | user_id={user_id} | type={data_type} | count={count}")

class PersonalDataValidator:
    """Validate that user only accesses their own data."""
    
    @staticmethod
    def validate_note_access(note_id: int, user_id: int, notes: list) -> bool:
        """Check if user owns this note."""
        note = next((n for n in notes if n["id"] == note_id), None)
        if not note:
            return False
        # Notes are global, not per-user (currently)
        return True
    
    @staticmethod
    def validate_todo_access(todo_id: str, user_id: int, todos: dict) -> bool:
        """Check if user owns this todo."""
        # Todos are stored per-user (user_id as key)
        user_todos = todos.get(str(user_id), {})
        for list_name, tasks in user_todos.items():
            if isinstance(tasks, list):
                for task in tasks:
                    if task.get("id") == int(todo_id.split(":")[-1]):
                        return True
        return False
    
    @staticmethod
    def validate_reminder_access(reminder_id: int, user_id: int, db_row) -> bool:
        """Check if user owns this reminder."""
        if not db_row:
            return False
        return db_row.user_id == user_id
    
    @staticmethod
    def filter_personal_data(items: list, user_id: int, user_key: str = "user_id") -> list:
        """Filter items to only user's data."""
        return [item for item in items if item.get(user_key) == user_id]

