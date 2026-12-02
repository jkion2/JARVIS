"""One-time Google login: `uv run python -m jarvis.google.login`

Opens your browser, asks you to approve JARVIS's access to your calendar events and tasks,
then saves the resulting token to secrets/google_token.json (gitignored).

Because the app isn't verified by Google, you'll see "Google hasn't verified this app".
That's expected for a personal app: click Advanced -> Go to JARVIS (unsafe).

For the headless server later: run this on your PC, then copy secrets/google_token.json over.
"""

import sys

from google_auth_oauthlib.flow import InstalledAppFlow
from pydantic import ValidationError

from jarvis.config import Settings
from jarvis.google.auth import SCOPES


def main() -> None:
    try:
        settings = Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        sys.exit(f"Configuration error - check your .env file:\n{exc}")

    client_file = settings.google_client_file
    if not client_file.is_file():
        sys.exit(
            f"Missing {client_file}. In Google Cloud Console create an OAuth client of type "
            "'Desktop app', download its JSON, and save it there."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPES)
    # Starts a temporary local web server on a random port to receive Google's redirect.
    creds = flow.run_local_server(port=0, prompt="consent", open_browser=True)

    settings.google_token_file.parent.mkdir(parents=True, exist_ok=True)
    settings.google_token_file.write_text(creds.to_json(), encoding="utf-8")
    print(f"Logged in. Token saved to {settings.google_token_file}. Restart JARVIS to use it.")


if __name__ == "__main__":
    main()
