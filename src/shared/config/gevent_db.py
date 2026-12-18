"""Let a database wait yield to other requests under gevent.

The API runs as one gevent worker (deploy/systemd/studio3-api.service: `-k gevent -w 1`).
`monkey.patch_all()` makes Python sockets cooperative, but psycopg2 talks to Postgres from C,
so without this every query froze the whole process: while one person's feed ran its ~25
queries, every other request on the server — a chat message, an unread badge — waited behind
it. Measured on 18 Dec against the dev database: six one-query requests sent together came back
one after another (2.7 s … 7.1 s), and an unread count sent beside a feed load took 9.9 s.

The wait callback below is psycopg2's documented hook for this (the same few lines the
`psycogreen` package ships): psycopg2 hands each wait on the socket to gevent, which runs other
greenlets until Postgres answers. COPY and LISTEN/NOTIFY don't work in this mode; the app uses
neither.
"""
import psycopg2
from psycopg2 import extensions


def gevent_wait_callback(conn, timeout=None):
    from gevent.socket import wait_read, wait_write

    while True:
        state = conn.poll()
        if state == extensions.POLL_OK:
            return
        if state == extensions.POLL_READ:
            wait_read(conn.fileno(), timeout=timeout)
        elif state == extensions.POLL_WRITE:
            wait_write(conn.fileno(), timeout=timeout)
        else:
            raise psycopg2.OperationalError(f"Bad result from poll: {state!r}")


def make_psycopg2_cooperative() -> bool:
    """Install the callback when gevent has patched this process; True if it did.

    Only gevent processes (wsgi.py, run.py) call this. A Celery worker or a script that never
    patched sockets keeps psycopg2's normal blocking mode."""
    try:
        from gevent import monkey
    except ImportError:
        return False
    if not monkey.is_module_patched("socket"):
        return False
    extensions.set_wait_callback(gevent_wait_callback)
    return True
