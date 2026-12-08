# 시나리오 2a: GitHub 웹훅 끊김 기록 (#148)

실험용 문서 커밋. 이 파일 변경이 `main` 에 머지될 때 Jenkins `backend-dev` 빌드가 도는지 본다.

- before: Jenkins 웹훅 비활성 상태에서 머지 (트리거 `githubPush()` 만)
- before 결과: 웹훅 비활성 13:33:51–13:49:33 KST, PR #149 머지(13:34:17) 전달 0건 · 빌드 없음
- `pollSCM` 추가(PR #150) 후 첫 빌드 #97 은 Jenkinsfile 을 `79b0aee`(웹훅 꺼진 동안 못 받은 커밋)에서 읽음 → 폴링 트리거 미등록
  - PR 브랜치 push 웹훅이 빌드 안 된 `main` 을 먼저 집음. 코드는 `00b0896` 으로 빌드 · 배포
  - 이 커밋 머지 빌드로 트리거 등록 확인
- after: Jenkins 웹훅 비활성 상태에서 머지. `pollSCM`(5분) 으로 빌드 시작 + Discord 폴링 시작 알림(PR #152) 기대
