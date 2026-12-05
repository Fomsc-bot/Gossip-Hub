"""One-time free OAuth helper to generate a YT_REFRESH_TOKEN with full Agent scopes.

Run locally ONLY if your existing YT_REFRESH_TOKEN lacks read/update/analytics scopes:
    python scripts/authorize_youtube_agent.py --client-secrets client_secret.json
"""

from __future__ import annotations

import argparse
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Authorize YouTube Data + Analytics scopes for Gossip Hub agents")
    parser.add_argument("--client-secrets", required=True, help="Path to OAuth desktop client_secret JSON")
    args = parser.parse_args()

    flow = InstalledAppFlow.from_client_secrets_file(args.client_secrets, scopes=SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    print("\n=== Copy this new YT_REFRESH_TOKEN into GitHub Actions Secrets ===")
    print(creds.refresh_token)


if __name__ == "__main__":
    main()
