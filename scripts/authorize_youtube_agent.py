"""One-time free OAuth helper to generate a YT_REFRESH_TOKEN with full Agent scopes.

Run locally if your existing YT_REFRESH_TOKEN only has youtube.upload scope and
needs read/update/comment/analytics scopes for Agent 2:

Option A (using your existing YT_CLIENT_ID & YT_CLIENT_SECRET):
    python scripts/authorize_youtube_agent.py --client-id YOUR_ID --client-secret YOUR_SECRET

Option B (using environment variables YT_CLIENT_ID / YT_CLIENT_SECRET):
    python scripts/authorize_youtube_agent.py

Option C (using a Google Cloud OAuth client_secret.json file):
    python scripts/authorize_youtube_agent.py --client-secrets client_secret.json
"""

from __future__ import annotations

import argparse
import os
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Authorize YouTube Data + Analytics scopes for Gossip Hub agents"
    )
    parser.add_argument("--client-secrets", help="Path to OAuth desktop client_secret JSON")
    parser.add_argument("--client-id", default=os.getenv("YT_CLIENT_ID", ""), help="Google OAuth Client ID")
    parser.add_argument("--client-secret", default=os.getenv("YT_CLIENT_SECRET", ""), help="Google OAuth Client Secret")
    args = parser.parse_args()

    if args.client_secrets:
        flow = InstalledAppFlow.from_client_secrets_file(args.client_secrets, scopes=SCOPES)
    elif args.client_id and args.client_secret:
        client_config = {
            "installed": {
                "client_id": args.client_id,
                "client_secret": args.client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        }
        flow = InstalledAppFlow.from_client_config(client_config, scopes=SCOPES)
    else:
        raise SystemExit(
            "Provide --client-secrets <file.json> OR --client-id and --client-secret "
            "(or set YT_CLIENT_ID and YT_CLIENT_SECRET env vars)."
        )

    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    print("\n=== Copy this new YT_REFRESH_TOKEN into GitHub Actions Secrets ===")
    print(creds.refresh_token)


if __name__ == "__main__":
    main()
