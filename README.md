# SMA · 일정관리 에이전트

자연어로 받은 일정에서 빠진 정보를 더 묻고, 이동과 준비 시간을 계산한 뒤 Google Calendar에 일정과 알림을 등록하는 기말 팀프로젝트 실험판이다. 모든 시각은 한국 시간(Asia/Seoul)으로 표시한다.

## 사용자와 하루

가상 사용자 한 명을 가정한다. 아침에는 오후 팀 발표 시간만 입력하고, 앱의 질문에 답해 종료 시각과 이동 방법을 알려준다. 낮에는 조회한 이동 시간에 맞춰 슬라이드 점검·발표 리허설 시간을 검토한다. 저녁에는 다음 일정의 초안을 확인하고 캘린더에 등록한다. 수업 시연은 직접 만든 테스트 캘린더, 가상 일정과 공개 장소로 한다. 지도와 캘린더는 실제 서비스에 연결한다.

## 동작과 수업 기술

1. **펑션 콜링** — Ollama가 `update_schedule_draft`로 초안에 반영할 정보를 넘긴다. 초안 검증과 조회 결과 또는 실패 이유를 다음 대화에 도구 응답으로 제공한다. 화면의 **처리 기록**에서 모델 호출과 외부 조회에 걸린 시간을 확인한다.
2. **LangGraph** — 할 일이나 일정에서 알려진 내용과 준비 제안을 먼저 보여주고, 빠진 정보를 묻는다. 사용자는 같은 초안에 일정 정보와 준비 계획을 다시 수정할 수 있다. 필요한 정보가 모이면 경로와 캘린더를 조회하고, 확정 버튼을 누른 뒤에만 등록한다.

Python이 한국 시간의 상대 날짜와 요일을 계산하고, 기존 일정과 겹치는 시간을 검사한다. 준비 과제는 시작 또는 출발 전에 배치한다. 도착이 필요한 본 일정에는 기본 도착 여유 10분을 적용한다. 출발 자체가 일정인 여행은 지정한 출발 시각부터 이동을 계산한다. 본 일정·출발·준비 블록에는 기본 10분 전 팝업 알림을 지정한다. 시간이 부족한 준비 과제, 겹치는 일정, 지도 출처는 초안에 표시한다. 기말 시연 환경은 학교 GPU의 Ollama이며, 모델 실행 화면도 캡처한다.

| 경로 | 역할 |
| --- | --- |
| `app.py` | Gradio 화면, 세션, 초안 확정 |
| `sma/agent.py` | Ollama 펑션 콜링, LangGraph 분기 |
| [`prompts/schedule_agent.txt`](prompts/schedule_agent.txt) | 대화와 초안 편집 규칙. 모델 호출마다 파일을 읽으므로 저장 후 다음 모델 응답에 적용 |
| `sma/domain.py` | 입력 검증, 시간·충돌·알림 계산 |
| `sma/providers.py` | Google Routes API, Calendar API |
| `auth_calendar.py` | 브라우저에서 사용자 OAuth 승인 |

## 공통 설정

### Google Calendar

1. [Google Cloud Console](https://console.cloud.google.com/)에서 Google Calendar API를 켠다.
2. [Google Python 빠른 시작](https://developers.google.com/workspace/calendar/api/quickstart/python)에 따라 OAuth 동의 화면과 **Desktop app** OAuth 클라이언트를 만든다. 외부 앱이 테스트 상태면 OAuth 동의 화면의 **Audience → Test users**에 로그인할 계정을 넣는다.
3. 클라이언트 JSON을 다운로드한다. Google Calendar에서 새 테스트 캘린더를 직접 만들고 설정의 **캘린더 통합 → 캘린더 ID**를 복사한다. 아래 Windows 절차로 로그인하고 `.env`의 `SMA_CALENDAR_ID`에 해당 ID를 넣는다.
4. 각 팀원이 자기 Google 계정으로 OAuth를 승인한다. 실험판은 직접 소유한 캘린더의 이벤트에 접근하는 범위만 요청한다. 모바일에서 알림을 보려면 기기 알림 권한과 캘린더 동기화를 확인한다.

### Google Maps

[Google Routes API 설정](https://developers.google.com/maps/documentation/routes/cloud-setup)에 따라 결제 계정을 연결하고 **Routes API**를 켠 뒤, 이 API로 제한한 키를 만든다. `.env`의 `SMA_MAPS_API_KEY`에 넣는다. 지도는 요청에 따라 과금될 수 있다. Google API를 사용할 수 없는 구간은 사용자에게 장소·이동수단을 다시 묻거나 본인이 지도에서 확인한 소요 시간 입력을 받는다. 예를 들어 **“지도에서 확인하니 45분 걸려”**라고 답하면, 앱이 출처를 사용자 입력으로 표시한다.

대중교통은 도착 목표 시각을 API에 보낸다. 반환된 운행 출발 시각을 확인할 수 있는 경우 출발 계산에 반영한다. 자동차 시간은 실시간 교통을 반영하지 않는 예상값이다. 한국 지역의 지원 여부와 결과는 실제 출발지·도착지 조합으로 확인한다.

## Windows PowerShell

Python 3.12와 [Windows용 Ollama](https://docs.ollama.com/windows)를 설치한다. Ollama를 실행한 뒤 아래 명령을 사용한다.

```powershell
git clone https://github.com/rhodrls4121/SMA.git
cd SMA
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
ollama pull qwen2.5:3b
.\.venv\Scripts\python.exe auth_calendar.py "C:\경로\client_secret.json"
```

`.env`에 캘린더 ID와 지도 키를 설정한 후 `run-sma.cmd`를 더블 클릭하거나 PowerShell에서 실행한다. 앱이 시작되면 기본 브라우저가 열린다.

```powershell
.\run-sma.cmd
```

Ollama 주소와 모델은 `SMA_OLLAMA_URL`, `SMA_OLLAMA_MODEL`에서 조정할 수 있다. 모델을 바꿀 때 실제 펑션 콜링 한 건을 먼저 검증한다.

## Ollama 속도 측정

Windows PowerShell에서 `.\run-sma.cmd --benchmark`를 실행한다. Codespaces나 Linux에서는 `.venv/bin/python -m sma.benchmark`를 사용한다. 앱과 동일한 일정 펑션콜링 요청을 다섯 번 보내고 서버가 보고한 로딩 시간, 입력 처리 시간, 생성 속도, 모델 적재 위치를 표시한다. 같은 요청을 반복하므로 뒤의 요청에는 Ollama 캐시 효과가 포함될 수 있다. 벤치마크에서는 지도와 캘린더를 호출하지 않는다. 앱에서 각 서비스의 응답 시간은 **처리 기록**에 나온다.

## GitHub Codespaces

[Codespaces 시연 방법](docs/codespaces-demo.md)에 OAuth·지도 키 설정, Ollama 실행, 캘린더에서의 알림 확인 순서를 정리했다.

## 시연과 검증

- **정상** — “내일 14:00~15:00 팀 발표. 대중교통으로 갈 거고 발표 준비도 필요해.” 출발지·목적지 질문에 공개 장소를 답한다. 처리 기록과 일정·준비·이동·알림을 확인하고 확정한 뒤 테스트 캘린더에서 항목이 생성됐는지 확인한다.
- **예외 1** — “내일 발표가 있어.” 시작과 종료 같은 누락 정보가 있으면 되묻고, 확정 버튼이 비활성 상태인지 본다.
- **계획 수정** — “팀플 준비해야 해”라고 보내 준비 제안을 본다. “리허설은 빼고 자료조사를 45분으로 바꿔줘”처럼 답하고, 이후 날짜와 시간 정보를 채운다. “금요일에 본가 내려가”의 경우에는 초안의 날짜를 확인하고 출발 시각·장소·교통수단을 이어서 답한다.
- **예외 2** — 운행 경로가 없는 장소 조합을 입력한다. 경로 확인 실패가 표시되고, 지도에서 확인한 시간을 입력하면 출처를 사용자 입력으로 표시하는지 본다.
- **재시도** — 여러 건을 등록하다 오류가 나면 같은 초안을 다시 확정한다. 이미 등록한 항목은 동일한 일정 ID로 확인한 뒤 이어서 처리한다.
- **자동 검증** — `python -m unittest discover -s tests -v`. API 요청과 응답은 테스트에서만 대체하고, 실행 앱은 실제 서비스를 호출한다.

## API와 MCP 비교

| 서비스 | 이번 구현 | 확인한 공식 MCP |
| --- | --- | --- |
| Google Calendar | Calendar API v3 / 사용자 OAuth / 일정별 팝업 알림 | [Google Calendar MCP](https://developers.google.com/workspace/calendar/api/guides/configure-mcp-server)는 일정 생성 도구와 승인 흐름을 제공한다. |
| Google Maps | Routes API / API 키 / 이동 시간과 지도 링크 | [Maps Experience agent tools MCP](https://developers.google.com/maps/ai/maps-experience-agent-tools)는 `compute_routes`로 거리와 소요 시간을 반환한다. 현재 코드는 Routes API 키를 사용한다. |
| 국내 지도 후보 | 한국 경로는 운영할 구간에서 검증한다. | [네이버 Directions 5](https://api.ncloud-docs.com/docs/ai-naver-mapsdirections-driving), [카카오모빌리티 길찾기](https://developers.kakaomobility.com/guide/navi-api/directions.html), [TMAP 대중교통](https://transit.tmapmobility.com/guide/procedure)의 공식 API를 확인했다. |

## 보안·윤리·비용

시연에 실명·집 주소·개인 캘린더 데이터를 입력하지 않는다. OAuth 토큰과 지도 키는 로컬 비밀 파일 또는 Codespaces Secrets에 두며 모델의 입력과 처리 기록에 포함하지 않는다. Codespaces 시연 포트는 Private으로 유지한다. 모델의 도구 권한은 초안 수정으로 한정하며, Google Calendar 등록은 사용자의 확정 버튼과 기존 일정 조회 성공을 모두 요구한다.

날짜·시각·장소는 사용자가 준 근거에 맞춰 검증하고, 준비 시간은 제안으로 표시한다. 이동 시간은 Google Routes 응답 또는 사용자가 직접 입력한 값으로 계산하며 출처를 초안에 표시한다. 경로가 없으면 수정 또는 직접 입력을 받는다. 캘린더 조회가 실패하면 미리보기는 볼 수 있지만 확정은 비활성화된다. 결제 계정의 지도 호출 사용량을 확인한다. 실험판은 한 번에 한 건의 당일 본 일정을 작성하며, 브라우저 세션을 닫으면 미확정 초안이 사라진다.
