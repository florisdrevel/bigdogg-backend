from supabase import create_client, Client, ClientOptions
from app.config import settings

supabase: Client = create_client(
    settings.supabase_url,
    settings.supabase_service_key
)


def new_auth_client() -> Client:
    """Throwaway client for sign-in/sign-up/refresh.

    Never call session-creating auth methods on the shared `supabase`
    client: supabase-py swaps its Authorization header to the user's JWT
    on SIGNED_IN/TOKEN_REFRESHED, which makes every later DB, storage and
    admin call run as that user instead of the service role.
    """
    return create_client(
        settings.supabase_url,
        settings.supabase_service_key,
        options=ClientOptions(persist_session=False, auto_refresh_token=False),
    )
