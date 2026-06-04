# 🔒 SECURITY AUDIT: User Data Isolation

## Current Status

### ✅ PROTECTED (with user_id checks)
- `/rem*` commands — user_id in DB
- `/list` — `ctx.user_id` check
- `/list_all` — filters by user_id
- `/clone` — `r.user_id != ctx.user_id` check
- `/info` — `r.user_id != ctx.user_id` check
- `/edit` — `r.user_id != ctx.user_id` check
- `/del` — `r.user_id != ctx.user_id` check
- `/pause`, `/resume` — user_id checks
- `/tz` — per-user settings
- `/quieton`, `/quietoff` — per-user

### ⚠️ NEEDS VERIFICATION
- `/notes` — check if filters by user
- `/note_*` — all note commands
- `/todo` — all todo commands
- `/todo_deadline` — new, check isolation
- `/note_archive`, `/note_restore` — new, check isolation
- `/birthdays` — check if filters by user
- `/search`, `/search_fuzzy` — check result filtering
- `/places` — check if filters by user
- `/digest` — per-user settings
- `/word` — per-user word lists
- `/export_ics` — per-user data

## Action Items

1. Add `@require_user_context` decorator to all personal data commands
2. Filter notes by user_id (or store as user-specific)
3. Ensure todos are per-user
4. Verify birthdays isolation
5. Check search result filtering
6. Audit places storage/access
7. Add audit logging for data access

## Notes Storage Model

Current: Global notes.json (not per-user!)
- **RISK**: Any user can see all notes via /notes
- **FIX**: Need to either:
  - Add user_id field to notes
  - Store notes per-user
  - Filter on /notes command

