"""Tests never reach the real Supabase project: its settings are blanked
before the app loads .env (load_dotenv doesn't override set variables), so
get_supabase() returns None unless a test supplies a fake."""

import os

os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_SECRET_KEY"] = ""
