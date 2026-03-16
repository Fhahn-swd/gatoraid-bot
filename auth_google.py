from google_auth_oauthlib.flow import InstalledAppFlow
import os

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

CLIENT_SECRET_PATH = os.getenv("GOOGLE_OAUTH_CLIENT_JSON", "./secrets/google_oauth_client.json")
TOKEN_PATH = os.getenv("GOOGLE_OAUTH_TOKEN_JSON", "./secrets/google_oauth_token.json")

def main():
    flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_PATH, SCOPES)

    # fixed port + fixed host to avoid mismatch / firewall weirdness
    creds = flow.run_local_server(
        host="127.0.0.1",
        port=8080,
        authorization_prompt_message="Please visit this URL: {url}",
        success_message="Authorization complete. You may close this tab.",
        open_browser=True,
    )

    os.makedirs(os.path.dirname(TOKEN_PATH), exist_ok=True)
    with open(TOKEN_PATH, "w", encoding="utf-8") as f:
        f.write(creds.to_json())

    print(f"✅ Saved token to: {TOKEN_PATH}")

if __name__ == "__main__":
    main()
