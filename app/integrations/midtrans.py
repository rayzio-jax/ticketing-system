import midtransclient

from app.core.config import settings

Snap = midtransclient.Snap(
    is_production=False,
    server_key=settings.midtrans_server_key,
    client_key=settings.midtrans_client_key,
)
