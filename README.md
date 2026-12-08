# SMA 일정관리에이전트

SMA(Schedule Management Agent)는 이동·과제·약속 등 다양한 일정을 대화로 계획하는 한국어 일정관리에이전트다. 일정을 평소 말투로 입력하면 빠진 정보를 하나씩 확인한다. 이동과 준비 시간을 계산한 뒤 초안을 보여주고, 사용자가 확정하면 Google Calendar에 일정과 알림을 등록한다. 시각은 한국 시간(Asia/Seoul)으로 표시한다.

**생성형AI활용프로그래밍 기말 팀프로젝트** · Ollama `qwen2.5:3b` · 펑션 콜링 · LangGraph · Gradio

## 사용자와 하루

가상 사용자 A는 팀 발표, 과제 마감, 장소가 다른 약속을 조율한다. 일정이 바뀔 때마다 달력, 지도, 알림을 따로 고치면서 출발 시간을 놓치거나 준비 시간이 부족해지는 일이 반복된다.

| 때 | 상황 | SMA가 돕는 일 |
| --- | --- | --- |
| 아침 | 오후 팀 발표와 준비 일정을 정한다. | 발표 장소와 끝나는 시각을 확인하고, 자료 점검과 리허설 시간을 배치한다. |
| 낮 | 이동해서 오후 2시까지 도착해야 한다. | 출발지와 목적지, 교통수단을 확인해 출발 시각을 계산하고 그 시각에 알림을 잡는다. |
| 저녁 | 과제 마감과 다음 날 할 일을 정리한다. | 마감과 작업 시작을 구분한다. 다른 일정을 먼저 말하면 과제 초안을 보류했다가 사용자 확인 뒤 이어간다. |

## 실행 방법

### 1. 로컬에서 먼저 실행

Python 3.12와 [Ollama](https://ollama.com/download)를 설치한다. Ollama가 실행 중이면 별도로 `ollama serve`를 실행할 필요가 없다.

**Windows PowerShell**

```powershell
git clone https://github.com/rhodrls4121/SMA.git
cd SMA
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
ollama pull qwen2.5:3b
.\run-sma.cmd
```

**Linux 또는 학교 GPU 서버**

```bash
git clone https://github.com/rhodrls4121/SMA.git
cd SMA
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
ollama pull qwen2.5:3b
.venv/bin/python app.py
```

기본 앱 주소는 `http://127.0.0.1:7860/`이다. Windows 실행 파일은 기본 브라우저를 연다. Linux에서는 주소를 브라우저에 직접 입력한다. 학교 GPU 서버에서 실행했다면 학교 실습 환경의 포트 연결로 Gradio를 연다. Ollama가 별도 주소에서 실행 중이면 `SMA_OLLAMA_URL`, 모델을 바꾸려면 `SMA_OLLAMA_MODEL`을 설정한다. 모델을 처음 불러오는 데 시간이 걸리면 실행 전에 `ollama run qwen2.5:3b "시연 준비 확인"`으로 한 번 불러온다.

지도와 캘린더를 연결하기 전에도 대화와 초안 생성을 시험할 수 있다. 이동에 필요한 소요 시간은 대화에 직접 입력할 수 있다. 완성된 초안은 **연결 없이 일정 파일(.ics) 받기**로 내보낼 수 있다.

### 2. 로컬 테스트에 Google 서비스 연결

#### Google Maps

[Routes API 설정](https://developers.google.com/maps/documentation/routes/get-api-key)에 따라 `computeRoutes`에 쓸 키를 발급받아 `.env`의 `SMA_MAPS_API_KEY`에 설정한다. Windows 로컬 모드에서는 **API 연결 설정 → 지도 키 저장**으로 암호화해 저장할 수도 있다. 시험용 [Maps Demo Key](https://developers.google.com/maps/demo-key)는 허용 범위와 일일 한도가 있으므로 리허설에서 실제 시연 경로를 확인한다.

대중교통은 지정한 출발 또는 도착 시각을 Google에 전달한다. 앱은 가능한 경우 운행 정보를 출발 시각 계산에 사용한다. 자동차 예상 시간에는 실시간 교통이 반영되지 않는다. 경로가 없으면 장소나 교통수단을 구체적으로 알려주거나, “지도에서 확인하니 45분 걸려”처럼 소요 시간을 알려준다. 직접 입력한 시간은 초안에 출처가 표시된다.

#### Google Calendar

1. Google Cloud 프로젝트에서 Calendar API를 켜고, 테스트 사용자만 접근하는 OAuth 동의 화면과 **데스크톱 앱** 유형 클라이언트를 만든다. 로그인할 테스트 계정을 추가한다. [Google Calendar Python 빠른 시작](https://developers.google.com/workspace/calendar/api/quickstart/python)
2. 테스트 계정으로 전용 캘린더를 만든다. **설정 → 캘린더 통합 → 캘린더 ID**를 찾아 `.env`의 `SMA_CALENDAR_ID`에 넣는다.
3. 다운로드한 클라이언트 JSON으로 승인을 실행한다. 아래 명령은 Windows 기준이다. Linux에서는 앞의 실행 파일 경로를 `.venv/bin/python`으로 바꾼다.

   ```powershell
   .\.venv\Scripts\python.exe auth_calendar.py "C:\경로\client_secret.json"
   ```

   앱은 기본적으로 `.secrets/calendar_token.json`에서 토큰을 읽는다. Windows 로컬의 **API 연결 설정**에서 테스트 캘린더 ID와 데스크톱 OAuth JSON을 입력하고 연결하는 방법도 있다.

4. 캘린더 조회가 성공한 초안에서 **확정하고 Google 캘린더에 저장**을 누른다. 테스트 캘린더에서 실제 날짜·시간과 알림 설정을 확인한다. 대화에서 “등록해줘”라고 하면 화면의 계획을 등록할지 확인한 뒤 저장한다.

### 3. 사용자별 Google 로그인 모드

운영 서버가 지도 키와 웹 OAuth 비밀 값을 관리한다. 사용자는 SMA 주소를 열어 **Google로 로그인**하고 캘린더 접근을 허용한다. 확정한 일정은 로그인한 계정의 기본 캘린더로 들어간다.

| 운영자 설정 | 값 |
| --- | --- |
| `SMA_PUBLIC_ORIGIN` | 로컬 시험은 `http://localhost:7870`. 공개 배포는 실제 HTTPS 주소 |
| `SMA_PORT` | 로컬 시험 예시는 `7870` |
| `SMA_MAPS_API_KEY` | 서버가 `computeRoutes`에 사용할 키 |
| `SMA_GOOGLE_CLIENT_ID` | Calendar API를 켠 프로젝트의 **웹 애플리케이션** OAuth 클라이언트 ID |
| `SMA_GOOGLE_CLIENT_SECRET` | 웹 OAuth 클라이언트 비밀 값 |

Google Cloud의 승인된 리디렉션 URI는 SMA 주소 뒤에 `/auth/google/callback`을 붙인 값이다. 예를 들어 로컬은 `http://localhost:7870/auth/google/callback`이다. 접속할 때도 동일한 호스트와 포트를 사용한다. OAuth 테스트 모드에서는 로그인할 계정을 테스트 사용자로 등록한다. 요청하는 권한은 소유한 캘린더의 이벤트를 읽고 쓸 수 있는 `calendar.events.owned`이다. [Google 웹 서버 OAuth 안내](https://developers.google.com/identity/protocols/oauth2/web-server) · [Calendar 권한 안내](https://developers.google.com/workspace/calendar/api/auth)

설정을 `.env`나 서버 비밀 설정에 넣고 실행한다.

```powershell
.\.venv\Scripts\python.exe app.py --hosted
```

Linux에서는 `.venv/bin/python app.py --hosted`를 사용한다. 브라우저에서 `SMA_PUBLIC_ORIGIN`의 루트로 접속한다. 로그인 세션과 활성 초안은 서버 메모리에 있다. 재시작 뒤에는 새로 로그인해야 하므로 발표 도중 서버를 재시작해야 할 상황에 대비해 시연 영상을 준비한다. 여러 사용자에게 배포할 경우 HTTPS와 실제 OAuth 리디렉션 주소까지 운영 환경에 맞춰 구성한다.

## 수업에서 적용한 기술

| 기술 | 적용한 이유 | 코드와 확인 방법 |
| --- | --- | --- |
| **펑션 콜링** | 일상 문장에서 날짜·시간·장소·준비 같은 항목을 구조화한다. | Ollama가 `update_schedule_draft`를 호출한다. 화면의 **처리 기록**에서 도구 이름과 경과 시간을 확인할 수 있다. [프롬프트](prompts/schedule_agent.txt) · [에이전트 코드](sma/agent.py) |
| **LangGraph** | 누락 정보, 경로 조회 실패, 사용자 승인에 따라 다음 동작이 달라진다. | 대화 해석, 초안 검증, 초안 생성, 확정·등록을 상태에 따라 분기한다. [그래프 코드](sma/agent.py) |

외부 도구 연동은 Google Routes API와 Google Calendar API를 사용한다. 필수 수업 기술은 위 두 가지로 충족한다. [Google Calendar MCP](https://developers.google.com/workspace/calendar/api/guides/configure-mcp-server)와 [Google Maps MCP](https://developers.google.com/maps/ai/maps-experience-agent-tools)는 연동 방식 검토에 참고했다.

```mermaid
flowchart TD
    A["Gradio 일정 대화"] --> B["현재 초안과 사용자 요청 해석"]
    L["Ollama 구조화 도구 호출"] --> B
    B --> C{"일정 정보가 충분한가?"}
    C -- 추가 확인 --> D["누락된 정보 한 가지 질문"]
    D --> A
    C -- 충분함 --> E["경로와 캘린더 충돌 조회"]
    E --> F["이동·준비·알림을 담은 초안"]
    F -- 수정 요청 --> B
    F -- 사용자 확정 --> G["Google Calendar에 등록"]
```

단순 알림에는 필요한 날짜와 시각만 확인한다. 여행이나 과제처럼 여러 단계가 필요한 계획에는 준비·후속 단계를 붙인다. 이동 일정은 어느 시각이 기준인지 확인하고, 이동 구간이 식사 시간대와 겹칠 때만 식사를 물어본다. “2시까지 도착하고 출발할 때 알려줘”처럼 도착 목표와 알림 시각의 관계가 다르면 두 정보를 따로 유지한다.

| 경로 | 역할 |
| --- | --- |
| [`app.py`](app.py) | Gradio 입력, 미리보기, 처리 기록, 확정 화면 |
| [`sma/agent.py`](sma/agent.py) | Ollama 도구 호출, 대화 상태, 승인과 LangGraph 분기 |
| [`sma/domain.py`](sma/domain.py) · [`sma/korean_time.py`](sma/korean_time.py) | 한국어 날짜·시각 해석, 이동·준비·알림 계산 |
| [`sma/providers.py`](sma/providers.py) · [`sma/hosted.py`](sma/hosted.py) | 지도·캘린더 조회와 등록, 사용자별 OAuth 세션 |
| [`tests/`](tests/) | 대화, 이동 시각, 등록 승인, 세션 격리, 파일 내보내기 검증 |

## 기말 시연과 검증

대표 요청의 시연 순서는 **Gradio 입력 → Ollama 도구 선택 → 처리 기록 확인 → 일정 초안 검토 → 승인 후 테스트 캘린더 확인**이다. 날짜는 시연하는 날을 기준으로 미래로 잡고, 공개 장소와 가상 일정만 사용한다.

| 상황 | 입력과 확인할 결과 |
| --- | --- |
| 정상 | “내일 14:00~15:00 팀 발표. 대중교통으로 갈 거고 발표 준비도 필요해.” → **처리 기록**에서 `Ollama → update_schedule_draft`를 확인한다. “오산역에서 수원역까지 갈 거야”, “오후 1시 45분까지 도착”으로 답한다. 화면에서 식사나 후속 일정을 묻는 경우 “식사 생략”, “생략”으로 답할 수 있다. 이동·발표·준비 블록과 알림을 검토하고 확정한 뒤 테스트 캘린더를 확인한다. |
| 예외 1 · 시각 모호 | “내일 2시까지 오산에서 서울 가야 하는데 출발시간에 알람 맞춰줘.” → 2시가 오전인지 오후인지 묻는다. “오후”라고 답하면 초안에 도착 목표 `14:00`이 표시된다. 교통수단을 정한 뒤 계산된 출발 시각에 알림이 붙는지 확인한다. |
| 예외 2 · 장소 일부 일치 또는 경로 없음 | “내일 오후 2시까지 오산역에서 화성 올림푸스 화산까지 대중교통으로 갈 거야”처럼 지도에서 이름을 일부만 찾는 요청을 보낸다. 장소를 다시 확인하고 계산된 이동 시간이 나오지 않는지 살핀다. 경로가 없는 구간에서는 장소·교통수단을 고치거나 직접 소요 시간을 입력할 수 있다. |

자동 테스트는 외부 API 응답을 대체해 반복 실행할 수 있다.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Linux에서는 `.venv/bin/python -m unittest discover -s tests -v`를 실행한다. Windows에서 `.\run-sma.cmd --benchmark`, Linux에서 `.venv/bin/python -m sma.benchmark`를 실행하면 샘플 펑션 콜링 지연시간을 볼 수 있다. 학교 GPU에서는 대표 요청을 보낸 뒤 `ollama ps`에서 모델명과 `PROCESSOR`를 확인해 실행 화면을 캡처한다. [GitHub Codespaces 시연 방법](docs/codespaces-demo.md)

기말 제출에는 GitHub 저장소 외에 **6~8쪽 PPT 보고서**, **2쪽 AI 활용 보고서**(핵심 장면 5개 이상과 결과·조치), **3분 백업 시연 영상**, **인당 1쪽 개인 기여 기술서와 커밋 링크**, **동료평가**가 필요하다. 발표는 학교 GPU 서버의 실시간 시연과 함께 10분이다.

## 보안·윤리·비용

- **시연 데이터** — 공개 장소, 가상 일정, 전용 테스트 캘린더를 사용한다. 실명, 집 주소, 실제 연락처와 개인 일정을 시연 입력이나 저장소에 넣지 않는다. Google에 로그인한 계정의 토큰은 로컬 파일, Windows 보호 저장소 또는 운영 서버의 세션에서만 관리한다.
- **최악의 오작동** — 오전·오후를 잘못 판단하거나 모델이 다른 일정으로 오인하면 사용자가 약속을 놓칠 수 있다. 모호한 시각은 되묻고, 사용자가 확인할 때까지 초안과 등록을 구분한다. 캘린더를 조회할 수 없으면 등록을 막는다.
- **중복 등록과 정보 유출** — 여러 건을 쓰다 실패하면 같은 계획의 항목 ID를 사용해 이미 저장된 항목을 식별한다. 모델 도구는 초안 변경을 제안하며, API 키와 OAuth 토큰은 프롬프트나 처리 기록에 넣지 않는다. `.env`, OAuth JSON, 토큰은 커밋에서 제외한다.
- **비용과 한계** — Ollama는 로컬 또는 학교 GPU에서 실행한다. Google Routes는 프로젝트의 키, 사용량 한도와 요금 정책을 따른다. 캘린더 알림은 계산된 시각에 설정되며, 실제 도착 여부나 기기의 알림 수신은 SMA에서 감지하지 않는다.
