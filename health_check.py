"""Enhanced health check with detailed diagnostics."""
import asyncio
import logging
import psutil
import sqlite3
from pathlib import Path
from datetime import datetime

log = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent / "Data" / "reminders.db"
NOTES_PATH = Path(__file__).parent / "Data" / "notes.json"

class HealthCheck:
    """Comprehensive health check system."""
    
    @staticmethod
    def check_database() -> dict:
        """Check database accessibility."""
        try:
            conn = sqlite3.connect(DB_PATH, timeout=2)
            cursor = conn.execute("SELECT COUNT(*) FROM reminders")
            count = cursor.fetchone()[0]
            conn.close()
            return {
                "status": "ok",
                "reminders_count": count,
                "message": f"{count} reminders in DB",
            }
        except Exception as e:
            return {
                "status": "error",
                "message": f"DB check failed: {e}",
            }
    
    @staticmethod
    def check_files() -> dict:
        """Check if critical JSON files are readable."""
        files_to_check = [
            ("notes", NOTES_PATH),
            ("todos", Path(__file__).parent / "Data" / "todos.json"),
            ("birthdays", Path(__file__).parent / "Data" / "birthdays.json"),
        ]
        
        results = {}
        for name, path in files_to_check:
            try:
                if path.exists():
                    size = path.stat().st_size
                    results[name] = {
                        "exists": True,
                        "readable": True,
                        "size_bytes": size,
                    }
                else:
                    results[name] = {
                        "exists": False,
                        "readable": False,
                    }
            except Exception as e:
                results[name] = {
                    "exists": path.exists(),
                    "readable": False,
                    "error": str(e),
                }
        
        return results
    
    @staticmethod
    def check_memory() -> dict:
        """Check system and process memory."""
        try:
            process = psutil.Process()
            proc_memory = process.memory_info()
            virtual_memory = psutil.virtual_memory()
            
            return {
                "process_rss_mb": round(proc_memory.rss / 1024 / 1024, 2),
                "process_vms_mb": round(proc_memory.vms / 1024 / 1024, 2),
                "system_memory_percent": virtual_memory.percent,
                "system_available_mb": round(virtual_memory.available / 1024 / 1024, 2),
                "warning": "HIGH_MEMORY" if virtual_memory.percent > 80 else None,
            }
        except Exception as e:
            return {"error": str(e)}
    
    @staticmethod
    def check_disk() -> dict:
        """Check disk space."""
        try:
            data_dir = Path(__file__).parent / "Data"
            disk_usage = psutil.disk_usage(str(data_dir))
            
            return {
                "used_percent": disk_usage.percent,
                "free_mb": round(disk_usage.free / 1024 / 1024, 2),
                "total_mb": round(disk_usage.total / 1024 / 1024, 2),
                "warning": "LOW_SPACE" if disk_usage.percent > 90 else None,
            }
        except Exception as e:
            return {"error": str(e)}
    
    @staticmethod
    async def full_check() -> dict:
        """Run full health check."""
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "database": HealthCheck.check_database(),
            "files": HealthCheck.check_files(),
            "memory": HealthCheck.check_memory(),
            "disk": HealthCheck.check_disk(),
        }

async def get_health_summary() -> str:
    """Get human-readable health summary."""
    check = await HealthCheck.full_check()
    
    lines = [
        "🏥 **BOT HEALTH CHECK**",
        f"Time: {check['timestamp']}",
        "",
        "Database:",
        f"  Status: {check['database']['status'].upper()}",
        f"  Reminders: {check['database'].get('reminders_count', 'N/A')}",
        "",
        "Files:",
        f"  Notes: {'✓' if check['files']['notes']['readable'] else '✗'}",
        f"  Todos: {'✓' if check['files']['todos']['readable'] else '✗'}",
        "",
        "Memory:",
        f"  Process: {check['memory'].get('process_rss_mb', 'N/A')} MB",
        f"  System: {check['memory'].get('system_memory_percent', 'N/A')}%",
        "",
        "Disk:",
        f"  Usage: {check['disk'].get('used_percent', 'N/A')}%",
        f"  Free: {check['disk'].get('free_mb', 'N/A')} MB",
    ]
    
    return "\n".join(lines)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import asyncio
    print(asyncio.run(get_health_summary()))
