# SMA 일정관리에이전트

## 프로젝트 소개

SMA(Schedule Management Agent)는 이동, 과제, 약속처럼 여러 조건이 얽힌 일정을 한국어 대화로 계획하는 앱이다. 필요한 정보를 한 가지씩 물어보고, 확인한 답은 현재 초안에 유지한다. 이동·준비·알림이 포함된 시간표를 미리 보여주며, 사용자가 확정하면 Google Calendar에 등록한다. 기준 시간대는 한국 시간(Asia/Seoul)이다.

## 설치 및 실행 방법

Python 3.12와 [Ollama](https://ollama.com/download)를 설치하고 Ollama를 실행한다. ZIP으로 내려받았다면 압축을 푼 SMA 폴더에서 환경 설정부터 진행한다.

### Windows PowerShell

```powershell
git clone https://github.com/rhodrls4121/SMA.git
cd SMA
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
ollama pull qwen2.5:3b
.\run-sma.cmd
```

### Linux

```bash
git clone https://github.com/rhodrls4121/SMA.git
cd SMA
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
ollama pull qwen2.5:3b
.venv/bin/python app.py
```

기본 주소는 [http://127.0.0.1:7860/](http://127.0.0.1:7860/)이다. Google 서비스 연결 전에도 일정 대화, 수동 이동 시간 입력, 완성된 시간표의 `.ics` 내보내기를 사용할 수 있다. Ollama가 별도 주소에서 실행 중이라면 `SMA_OLLAMA_URL`을 설정한다.

### Google 서비스 연결

| 실행 모드 | 지도 | 캘린더 |
| --- | --- | --- |
| 기본 로컬 실행 | 서버 설정의 Routes API 키 또는 사용자가 입력한 이동 시간 | 설정한 테스트 캘린더에 직접 등록하거나 `.ics`로 내보내기 |
| 사용자별 Google 로그인 | 운영 서버의 Routes API 키 | Google 로그인으로 연결한 계정의 기본 캘린더 |

**기본 로컬 실행에서 직접 등록하기**

1. Google Cloud에서 Calendar API를 켜고 **데스크톱 앱 OAuth 클라이언트**를 만든다. 테스트 모드라면 로그인할 계정을 테스트 사용자로 추가한다.
2. 전용 테스트 캘린더 ID를 `.env`의 `SMA_CALENDAR_ID`에 넣고, 다운로드한 OAuth JSON으로 인증한다. Windows 로컬에서는 **API 연결 설정**에서 지도 키와 테스트 캘린더를 연결하는 방법도 있다.

   ```powershell
   .\.venv\Scripts\python.exe auth_calendar.py "C:\경로\client_secret.json"
   ```

   Linux에서는 실행 파일 경로에 `.venv/bin/python`을 사용한다. 자동 경로 조회에 사용할 [Google Routes API 키](https://developers.google.com/maps/documentation/routes/get-api-key)는 `SMA_MAPS_API_KEY`에 설정한다.

**사용자별 Google 로그인 모드**

Google Cloud에서 Calendar API를 켠 프로젝트의 **웹 애플리케이션 OAuth 클라이언트**를 사용한다. 다른 PC에서 동일한 주소로 서버를 직접 실행할 때는 기존 운영자 설정을 새 PC의 `.env`에 넣는다. 예시의 `your_...` 값은 발급받은 설정값으로 바꾼다.

```dotenv
SMA_PUBLIC_ORIGIN=http://localhost:7870
SMA_PORT=7870
SMA_MAPS_API_KEY=your_routes_key
SMA_GOOGLE_CLIENT_ID=your_web_client_id
SMA_GOOGLE_CLIENT_SECRET=your_web_client_secret
```

Google Cloud의 승인된 리디렉션 URI에 `http://localhost:7870/auth/google/callback`을 등록한다. 같은 콜백 주소가 이미 등록돼 있으면 기존 클라이언트를 재사용할 수 있다. OAuth 테스트 모드라면 해당 Google 계정이 테스트 사용자여야 한다. 공개 서버에서는 실제 HTTPS 주소를 `SMA_PUBLIC_ORIGIN`과 리디렉션 URI에 반영한다. [Google 웹 서버 OAuth 안내](https://developers.google.com/identity/protocols/oauth2/web-server)

```powershell
.\.venv\Scripts\python.exe app.py --hosted
```

Linux에서는 `.venv/bin/python app.py --hosted`를 사용한다. 브라우저에서 [http://localhost:7870/](http://localhost:7870/)을 열고 **Google로 로그인**한 뒤 캘린더 접근을 허용한다. 각 사용자의 확정 일정은 로그인한 계정의 기본 캘린더에 들어간다. 호스팅 세션은 서버 메모리에 유지되므로 재시작하면 다시 로그인해야 한다. [Codespaces 실행 방법](docs/codespaces-demo.md)

## 사용법과 예시

1. **하고 싶은 일 말하기** — “야 나 서울갈려고”라고 말하면 서울행 초안을 만들고 출발·도착 중 어떤 시각을 기준으로 잡을지 묻는다.
2. **필요한 항목 채우기** — “도착으로 1시까지”는 같은 서울행의 답으로 반영한다. 오전·오후만 한 번 더 확인하고, “오후”라고 답하면 도착 목표를 `13:00`으로 잡는다.
3. **미리보기 검토하기** — 날짜, 출발지와 교통수단을 정하면 예상 이동 시간, 출발·도착·알림 시각을 확인할 수 있다. 자동 경로 조회가 어려우면 “45분 걸려”처럼 실제 이동 시간을 알려준다.
4. **확정하거나 내보내기** — 초안과 시간표가 맞으면 확정 버튼을 누른다. Calendar 연결 없이 가져가려면 **일정 파일(.ics) 받기**를 선택한다.

| 주요 기능 | 예시 |
| --- | --- |
| 단순 알림 | “내일 오전 7시에 일어날 거니까 알람 맞춰줘”는 알림에 필요한 날짜와 시각을 확인한다. |
| 이동·활동 계획 | 출발 또는 도착 목표에 맞춰 경로와 알림을 계산한다. 활동과 이동의 시각을 따로 관리한다. |
| 준비와 후속 일정 | 복합 계획에서 준비 항목이나 다음 이동을 검토한다. |
| 일정 전환과 수정 | 새 일정으로 넘어갈 때 진행 중인 초안을 보류한다. 기존 값을 바꿀 때에는 변경 내용을 확인하고 반영한다. |

### 실행 화면

**같은 서울행에서 오전·오후만 확인**

![도착 기준이 반영된 서울행 초안에서 오전·오후를 확인하는 SMA 실행 화면](docs/images/dialogue-clarification.png)

**경로를 조회한 뒤 일정표 미리보기**

![이동 시간과 출발·예상 도착·알림 시각이 표시된 SMA 실행 화면](docs/images/schedule-preview.png)

### Python 클라이언트 예시

기본 로컬 모드가 실행 중일 때 Gradio의 `/message`에 입력을 보낸다. 앞 호출이 반환한 `history`를 다음 호출에 전달하고 동일한 클라이언트를 사용하면 대화를 이어갈 수 있다.

```python
from gradio_client import Client

client = Client("http://127.0.0.1:7860/")
history = []

for message in ("야 나 서울갈려고", "도착으로 1시까지", "오후"):
    _, history, _, preview, *_ = client.predict(
        message, history, api_name="/message"
    )
print(preview)
```

## 기술 스택 및 구조

| 기술 | 역할 |
| --- | --- |
| Python 3.12 · Gradio | 일정 대화, 초안, 시간표와 확정 화면 |
| Ollama · Qwen 2.5 3B | 일반 일정 입력의 문맥을 먼저 해석하고 펑션콜링으로 변경 후보를 제안 |
| LangGraph · Pydantic | 문맥 해석, 입력 근거 검증, 추가 질문, 미리보기, 승인을 상태에 따라 분기 |
| Google Routes API · Google Calendar API | 이동 경로 조회, 기존 일정 확인, 승인한 계획 등록 |
| FastAPI · SQLite | Google 로그인 모드와 Windows 로컬 초안 보관 처리 |

```mermaid
flowchart LR
    A["일정 대화"] --> B["LLM 문맥 해석"]
    B --> C["입력 근거 검증"]
    C --> D{"필요한 정보가 있나"}
    D -->|부족함| E["한 가지 질문"]
    E --> A
    D -->|충분함| F["시간표 미리보기"]
    F -->|사용자 확정| G["Calendar 등록"]
```

| 경로 | 역할 |
| --- | --- |
| [`app.py`](app.py) | 화면과 Gradio 콜백 |
| [`sma/agent.py`](sma/agent.py) · [`prompts/schedule_agent.txt`](prompts/schedule_agent.txt) | 문맥 해석, 펑션콜링, 일정 상태와 승인 흐름 |
| [`sma/domain.py`](sma/domain.py) · [`sma/korean_time.py`](sma/korean_time.py) | 일정 데이터, 한국어 날짜·시각, 계획 계산 |
| [`sma/providers.py`](sma/providers.py) · [`sma/hosted.py`](sma/hosted.py) | 지도·캘린더 API와 Google 로그인 |
| [`sma/draft_store.py`](sma/draft_store.py) · [`sma/ical_export.py`](sma/ical_export.py) | 로컬 초안 보관과 일정 파일 내보내기 |
| [`tests/`](tests/) | 문맥, 날짜·시각, 승인, 외부 API, 세션 회귀 테스트 |

## 기여 방법·라이선스·연락처

- **기여 방법** — 이슈에 재현 입력, 기대 동작, 실제 결과를 남긴다. 변경은 브랜치에서 작업하고 테스트 결과와 함께 Pull Request를 제출한다. API 키, OAuth JSON, 토큰은 로컬 설정에 보관한다.
- **라이선스** — 저장소의 별도 라이선스는 미지정 상태다. 사용·재배포 조건은 제작자에게 문의한다.
- **제작자·연락처** — GitHub [rhodrls4121](https://github.com/rhodrls4121). 오류 신고와 질문은 [SMA 저장소 이슈](https://github.com/rhodrls4121/SMA/issues)에 남긴다.

**자동 테스트**

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Linux에서는 `.venv/bin/python -m unittest discover -s tests -v`를 실행한다. 자동 테스트는 외부 API 응답을 대체하여 반복 검증한다.
