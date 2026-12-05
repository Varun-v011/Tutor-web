"""
services/supabase_service.py
─────────────────────────────
Supabase has been replaced by local PostgreSQL + SQLAlchemy.
This stub exists so any remaining imports don't crash.
All functions return None gracefully — migrate callers to db_service.py.
"""

import logging

logger = logging.getLogger(__name__)

# No client created — Supabase credentials no longer required
supabase = None


def get_client():
    logger.warning("supabase_service.get_client() called — Supabase is disabled.")
    return None