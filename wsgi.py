"""WSGI entry for gunicorn (production)."""
# Must be first — before dotenv/threading/socketio — or gevent raises
# "RLock(s) were not greened" when Flask-SocketIO loads with async_mode=gevent.
from gevent import monkey

monkey.patch_all()

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
# Never override process env (Render/Docker inject real secrets there).
# override=True would let an empty .env.production wipe AWS_* at boot.
load_dotenv(BASE / ".env", override=False)
env = os.getenv("FLASK_ENV", "production")
load_dotenv(BASE / f".env.{env}", override=False)

sys.path.insert(0, str(BASE))

# Before the app opens any connection: a query must yield to other requests, not freeze them.
from src.shared.config.gevent_db import make_psycopg2_cooperative

make_psycopg2_cooperative()

from src.app import create_app

app = create_app()
