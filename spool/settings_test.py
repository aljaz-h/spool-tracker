from .settings import *  # noqa: F401,F403
from .settings import DATABASES

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Tests never use the real keys from .env. They run as a server set up
# without one: TMDB has a fake key (nearly every page asks it, and no
# request ever leaves this machine, see below), every other key, secret and
# OAuth app is not set up. A test that needs one sets it itself.
TMDB_API_KEY = "test-tmdb-key-not-real"
MDBLIST_API_KEY = ""
FANART_API_KEY = ""
TRAKT_CLIENT_ID = TRAKT_CLIENT_SECRET = ""
SIMKL_CLIENT_ID = SIMKL_CLIENT_SECRET = ""
MAL_CLIENT_ID = MAL_CLIENT_SECRET = ""
WETRAKR_CLIENT_ID = WETRAKR_CLIENT_SECRET = ""
GOOGLE_CLIENT_ID = GOOGLE_CLIENT_SECRET = ""
DROPBOX_APP_KEY = DROPBOX_APP_SECRET = ""
SPOOL_WRAPPED_SHARED_SECRET = ""
SENTRY_DSN = ""


# Tests never make a real request: anything but this machine (the test
# server the browser tests start, a local database or cache) fails at once,
# the same way an unknown host does. A test that needs a lookup patches
# socket.getaddrinfo itself.
def _block_network():
    import socket

    local = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "", None}
    db_host = (DATABASES.get("default") or {}).get("HOST")
    if db_host:
        local.add(db_host)
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _is_local(host):
        if isinstance(host, bytes):
            host = host.decode()
        return host in local or (isinstance(host, str) and host.startswith("127."))

    def getaddrinfo(host, *args, **kwargs):
        if not _is_local(host):
            raise socket.gaierror(socket.EAI_NONAME, f"network is blocked in tests ({host})")
        return real_getaddrinfo(host, *args, **kwargs)

    def _check(address):
        if isinstance(address, tuple) and address and not _is_local(address[0]):
            raise OSError(f"network is blocked in tests ({address[0]})")

    def connect(self, address):
        _check(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        _check(address)
        return real_connect_ex(self, address)

    socket.getaddrinfo = getaddrinfo
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex


_block_network()
