# SMA Codespaces 시연 방법

## 발표 전 한 번만 준비

1. Google Calendar에서 별도 테스트 캘린더를 만든 뒤 **설정 → 캘린더 통합**에서 ID를 확인한다. Calendar API를 켠 Google Cloud 프로젝트의 데스크톱 앱 OAuth JSON을 사용해 `python auth_calendar.py "C:\경로\client_secret.json"`을 실행한다. 브라우저 승인 후 생성된 `.secrets/calendar_token.json`은 개인 설정에 보관한다.
2. [개인 Codespaces secrets](https://github.com/settings/codespaces)에서 아래 세 값을 등록하고, 각 secret에 `rhodrls4121/SMA` 접근을 허용한다. 이미 Codespace가 켜져 있으면 중지 후 다시 시작한다.

| Secret 이름 | 넣을 값 |
| --- | --- |
| `SMA_CALENDAR_ID` | 테스트 캘린더의 **설정 → 캘린더 통합 → 캘린더 ID** |
| `SMA_CALENDAR_TOKEN_JSON` | Windows 브라우저 OAuth 승인 후 생성된 `calendar_token.json` 전체 |
| `SMA_MAPS_API_KEY` | Google Cloud에서 발급한 **Routes API 키** |

3. [SMA 저장소](https://github.com/rhodrls4121/SMA)에서 **Code → Codespaces → Create codespace on main**을 선택한다. 컨테이너가 Python 3.12 가상 환경과 패키지를 설치할 때까지 기다린다.
4. Codespaces 터미널에서 [공식 Linux 안내](https://docs.ollama.com/linux)에 따라 Ollama를 설치하고 실행한다.

```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama serve
```

설치 로그에 `requires zstd for extraction`이 나오면 `sudo apt-get install -y zstd`로 압축 도구를 설치하고 Ollama 설치 명령을 다시 실행한다. Yarn 저장소 서명 오류 때문에 전체 APT 갱신이 실패한 경우, 이 Debian 컨테이너에서는 `sudo apt-get update -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/debian.sources -o Dir::Etc::sourceparts=-`로 Debian 목록을 갱신한다.

두 번째 터미널에서 모델을 받고 한 번 실행해 준비한다.

```bash
ollama pull qwen2.5:3b
ollama run qwen2.5:3b "시연 준비 확인이라고 답해줘."
.venv/bin/python -m unittest discover -s tests -v
```

Codespace를 다시 열었을 때 Ollama가 꺼져 있으면 첫 터미널에서 `ollama serve`만 다시 실행한다. 첫 응답을 기다리느라 시연이 끊기지 않도록 모델을 미리 불러온다. CPU에서 응답이 길어지면 앱을 시작할 때 `SMA_OLLAMA_TIMEOUT=180 .venv/bin/python app.py`로 대기 시간을 늘릴 수 있다.
모델에 한 번 질문한 뒤 `ollama ps`의 `PROCESSOR` 열로 CPU 또는 GPU를 확인한다. 앱의 **처리 기록**에는 Ollama와 지도·캘린더 조회에 걸린 시간이 표시된다.

## 시연 당일

1. 두 번째 터미널에서 `.venv/bin/python app.py`를 실행한다. 아래 **Ports → 7860 → Open in Browser**를 선택하고 포트는 **Private**로 둔다.
2. **입력 예시**에서 발표 예시를 선택하고 **보내기**를 누른다. [README의 사용 예시](../README.md#사용법과-예시)를 참고해 장소와 시각을 답한다.
3. **처리 기록**을 열어 `Ollama → update_schedule_draft`와 지도 조회를 보여준다. 오른쪽 화면의 준비·이동·발표와 알림 시각을 확인한 뒤 **확정하고 Google 캘린더에 저장**을 누른다.
4. 테스트 캘린더에서 새 일정 하나의 상세 화면을 열어 알림 설정까지 확인한다.
5. 예외 흐름이 필요하면 **새 일정**을 누르고 “내일 팀 발표가 있어”처럼 시각이 빠진 문장을 보낸다. 필요한 정보를 되묻는 화면을 보여준다.

### 리허설에서 확인할 항목

- Ollama가 첫 문장에서 도구를 실제로 호출하는지 확인한다.
- 사용하려는 두 장소와 교통수단으로 Google Routes가 경로를 돌려주는지 확인한다. 지도 응답이 없는 상황을 보여줄 때는, 별도로 지도에서 확인한 소요 시간을 입력하고 앱에 **사용자 입력**으로 표시되는 것을 보여준다.
- 테스트 캘린더에 항목과 알림 설정이 생성되는지 확인한다. 기기에서 실제 알림 수신을 시연하려면 별도의 가까운 시각으로 리허설한다.
- 기말 안내의 학교 GPU 실시간 시연과 Ollama 실행 화면 캡처는 학교 실습 환경에서 준비한다.

[GitHub Codespace 생성](https://docs.github.com/en/codespaces/developing-in-a-codespace/creating-a-codespace-for-a-repository) · [포트 전달](https://docs.github.com/en/codespaces/developing-in-a-codespace/forwarding-ports-in-your-codespace) · [개인 secrets](https://docs.github.com/en/codespaces/managing-your-codespaces/managing-your-account-specific-secrets-for-github-codespaces)
