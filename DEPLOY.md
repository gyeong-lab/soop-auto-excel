# SOOP 자동 엑셀 웹 배포 가이드

이 프로젝트는 **PostgreSQL(`DATABASE_URL`)**과 **로컬 SQLite**를 모두 지원합니다.
배포 시에는 데이터가 절대 날아가지 않도록 **Managed PostgreSQL**을 연결합니다.

## 1. 추천 배포 환경: Railway (월 $5~)
Railway는 WebSocket과 백그라운드 SOOP 연결이 잠들지 않고 24시간 유지되며, PostgreSQL DB가 1클릭으로 연결됩니다.

### 순서
1. GitHub에 새 레포지토리(예: `soop-auto-excel`)를 만들고 이 폴더를 푸시합니다:
   ```powershell
   git remote add origin https://github.com/내아이디/soop-auto-excel.git
   git push -u origin main
   ```
2. [Railway](https://railway.app) 로그인 → **New Project** → **Deploy from GitHub repo** → `soop-auto-excel` 선택
3. 같은 프로젝트 안에서 **+ New** → **Database** → **Add PostgreSQL** 클릭
4. 웹 서비스의 **Variables** 탭에서:
   - `DATABASE_URL`: PostgreSQL 서비스의 `DATABASE_URL` 참조 연결
   - `SOOP_EXCEL_SECRET`: 임의의 긴 영문/숫자 문자열 입력 (로그인 유지용)
5. **Settings → Networking → Generate Domain**을 누르면 공용 URL(`https://xxxx.up.railway.app`)이 생성됩니다!
   - 관리자 접속: `https://xxxx.up.railway.app`
   - OBS 오버레이: `https://xxxx.up.railway.app/overlay`

## 2. 대안: Render (Starter 플랜)
이 폴더에 `render.yaml`이 포함되어 있어, Render에서 **New → Blueprint**로 GitHub 레포지토리를 연결하면 웹 서버 + PostgreSQL DB가 한 번에 생성됩니다.
