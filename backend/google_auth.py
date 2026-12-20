"""One-time Google sign-in. Prints the refresh token to put in .env.
Run from the backend folder: python google_auth.py"""
from google_auth_oauthlib.flow import InstalledAppFlow

from app.config import get_settings
from app.google_sync import SCOPES


def main() -> None:
    settings = get_settings()
    if not (settings.google_client_id and settings.google_client_secret):
        raise SystemExit("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env first.")
    flow = InstalledAppFlow.from_client_config(
        {"installed": {
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }},
        SCOPES,
    )
    credentials = flow.run_local_server(port=0, open_browser=False, access_type="offline", prompt="consent")
    print(f"\nAdd this line to backend/.env:\nGOOGLE_REFRESH_TOKEN={credentials.refresh_token}")


if __name__ == "__main__":
    main()
