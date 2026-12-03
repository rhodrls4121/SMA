import argparse
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from sma.config import Settings
from sma.providers import SCOPES


def main():
    parser = argparse.ArgumentParser(description="로컬 브라우저에서 테스트용 Google Calendar OAuth 승인")
    parser.add_argument("client_json", type=Path, help="Desktop OAuth 클라이언트 JSON 파일")
    options = parser.parse_args()
    settings = Settings.from_env()
    flow = InstalledAppFlow.from_client_secrets_file(str(options.client_json), SCOPES)
    creds = flow.run_local_server(host="localhost", port=0, access_type="offline", prompt="consent")
    settings.token_path.parent.mkdir(parents=True, exist_ok=True)
    with settings.token_path.open("w", encoding="utf-8") as file:
        file.write(creds.to_json())
    settings.token_path.chmod(0o600)
    print(f"OAuth 승인 완료. 토큰 파일 위치: {settings.token_path}")


if __name__ == "__main__":
    main()
