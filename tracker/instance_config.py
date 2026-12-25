"""Resolves Trakt/Simkl/TMDB credentials from the database first, falling
back to the .env-sourced Django settings when the database has nothing set
- lets an admin configure these from Settings without editing .env and
restarting containers, while not breaking an existing install that already
has working .env credentials and hasn't touched the new UI yet."""

from django.conf import settings

from .models import InstanceConfig


def get_trakt_credentials():
    cfg = InstanceConfig.load()
    return (
        cfg.trakt_client_id or settings.TRAKT_CLIENT_ID,
        cfg.get_trakt_client_secret() or settings.TRAKT_CLIENT_SECRET,
    )


def get_simkl_credentials():
    cfg = InstanceConfig.load()
    return (
        cfg.simkl_client_id or settings.SIMKL_CLIENT_ID,
        cfg.get_simkl_client_secret() or settings.SIMKL_CLIENT_SECRET,
    )


def get_wetrakr_redirect_uri():
    """The Redirect URI registered on the WeTrakr app when it is not Spool's
    own callback ("" = use the callback). See InstanceConfig.wetrakr_redirect_uri."""
    return (InstanceConfig.load().wetrakr_redirect_uri or settings.WETRAKR_REDIRECT_URI).strip()


def get_wetrakr_credentials():
    cfg = InstanceConfig.load()
    return (
        cfg.wetrakr_client_id or settings.WETRAKR_CLIENT_ID,
        cfg.get_wetrakr_client_secret() or settings.WETRAKR_CLIENT_SECRET,
    )


def get_mal_credentials():
    cfg = InstanceConfig.load()
    return (
        cfg.mal_client_id or settings.MAL_CLIENT_ID,
        cfg.get_mal_client_secret() or settings.MAL_CLIENT_SECRET,
    )


def get_credentials(provider):
    if provider == "trakt":
        return get_trakt_credentials()
    if provider == "simkl":
        return get_simkl_credentials()
    if provider == "wetrakr":
        return get_wetrakr_credentials()
    if provider == "mal":
        return get_mal_credentials()
    raise ValueError(f"unknown provider: {provider!r}")


def get_tmdb_api_key():
    cfg = InstanceConfig.load()
    return cfg.get_tmdb_api_key() or settings.TMDB_API_KEY


def get_mdblist_api_key():
    cfg = InstanceConfig.load()
    return cfg.get_mdblist_api_key() or settings.MDBLIST_API_KEY


def get_fanart_api_key():
    cfg = InstanceConfig.load()
    return cfg.get_fanart_api_key() or settings.FANART_API_KEY


def get_doesthedogdie_api_key():
    cfg = InstanceConfig.load()
    return cfg.get_doesthedogdie_api_key() or settings.DOESTHEDOGDIE_API_KEY


def key_is_set(service):
    """True when the server has the key a scheduled job for this service
    needs. Jobs for a service without one skip quietly - no failed log, no
    notification - and simply work again on their next run once the owner
    sets it (Request G: "It's not a failure").

    trakt/simkl/wetrakr/mal: the OAuth app's client id (every request, or
    the token refresh, sends it). tmdb/mdblist/fanart: the API key.
    gdrive/dropbox: the backup OAuth app's client id. Anything else (Nuvio,
    AniList, Kitsu, the server folder, WebDAV) needs no server key."""
    getters = {
        "trakt": get_trakt_credentials,
        "simkl": get_simkl_credentials,
        "wetrakr": get_wetrakr_credentials,
        "mal": get_mal_credentials,
    }
    if service in getters:
        return bool((getters[service]()[0] or "").strip())
    if service == "tmdb":
        return bool((get_tmdb_api_key() or "").strip())
    if service == "mdblist":
        return bool((get_mdblist_api_key() or "").strip())
    if service == "fanart":
        return bool((get_fanart_api_key() or "").strip())
    if service == "doesthedogdie":
        return bool((get_doesthedogdie_api_key() or "").strip())
    if service in ("gdrive", "dropbox"):
        return bool((get_backup_credentials(service)[0] or "").strip())
    return True


def account_can_sync(account, now=None):
    """True when this member's connection can sync right now. Without the
    server key most services can't (Trakt, Simkl and WeTrakr send the app's
    client id with every request, TMDB its API key, and Google Drive and
    Dropbox backups refresh their login on every run). MyAnimeList is the
    exception: its API takes the member's own saved login alone and needs
    the server key only to refresh an expired login - so a MyAnimeList
    connection keeps syncing until that login runs out."""
    if key_is_set(account.provider):
        return True
    if account.provider == "mal":
        from django.utils import timezone

        expires = account.token_expires_at
        return expires is None or expires > (now or timezone.now())
    return False


def pair_can_sync(profile_id, provider):
    """account_can_sync for a (profile, service) pair from the logs."""
    if key_is_set(provider):
        return True
    if provider != "mal":
        return False
    from .models import ExternalAccount

    account = ExternalAccount.objects.filter(profile_id=profile_id, provider=provider).first()
    return account is not None and account_can_sync(account)


def get_spool_wrapped_config():
    """(spool_wrapped_url, sso_shared_secret) for the admin dashboard's
    "Manage Wrapped" button (views.manage_wrapped) - no .env fallback like
    the credentials above, since these have no corresponding Django
    setting; set via Settings' Server Integrations tab only."""
    cfg = InstanceConfig.load()
    return cfg.spool_wrapped_url, cfg.get_sso_shared_secret()


def get_backup_credentials(kind):
    """(client_id, client_secret) for a Google Drive ("gdrive") or Dropbox
    ("dropbox") backup destination's OAuth app - database first, .env
    fallback, same as the Trakt/Simkl credentials above."""
    cfg = InstanceConfig.load()
    if kind == "gdrive":
        return (
            cfg.google_client_id or settings.GOOGLE_CLIENT_ID,
            cfg.get_google_client_secret() or settings.GOOGLE_CLIENT_SECRET,
        )
    if kind == "dropbox":
        return (
            cfg.dropbox_app_key or settings.DROPBOX_APP_KEY,
            cfg.get_dropbox_app_secret() or settings.DROPBOX_APP_SECRET,
        )
    raise ValueError(f"unknown backup provider: {kind!r}")


def _remembering(getter, pick=None):
    """Wraps a getter so the secrets it returns are hidden in logs and
    stored error messages from then on (tracker/redact.py). pick chooses
    the secret part of what it returns."""
    import functools

    from .redact import remember

    @functools.wraps(getter)
    def wrapper(*args, **kwargs):
        value = getter(*args, **kwargs)
        remember(pick(value) if pick else value)
        return value

    return wrapper


for _name in (
    "get_trakt_credentials", "get_simkl_credentials", "get_wetrakr_credentials", "get_mal_credentials",
    "get_tmdb_api_key", "get_mdblist_api_key", "get_fanart_api_key", "get_doesthedogdie_api_key",
    "get_backup_credentials",
):
    globals()[_name] = _remembering(globals()[_name])
# (url, shared secret): the url isn't a secret.
get_spool_wrapped_config = _remembering(get_spool_wrapped_config, pick=lambda value: value[1])
