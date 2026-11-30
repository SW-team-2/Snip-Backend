# deployctl.sh — 배포 이력 · 롤백

팀 서버의 배포 폴더(운영 `~/snip-backend`, 개발 `~/snip-backend-dev`)에서 쓴다.
**Jenkins 가 배포할 때마다 이 파일을 배포 폴더로 복사**하므로 서버에서 직접 고치지 않는다.

```bash
cd ~/snip-backend
./deployctl.sh history              # 최근 10건 (history 30 → 30건)
./deployctl.sh rollback prod-30 --dry-run                       # 검사만, 변경 없음
./deployctl.sh rollback prod-30 --reason "prod-31 배포 후 5xx 급증"   # 실제 롤백
```

## 배포 이력 (`deploy-history.jsonl`)

배포 폴더에 한 줄에 JSON 하나로 쌓인다.

| type | 언제 | 필드 |
| --- | --- | --- |
| `deploy` | Jenkins 배포가 헬스 체크까지 성공했을 때 | `ts`, `image`, `image_tag`, `commit`, `build_number`, `alembic_head` |
| `rollback` | 롤백을 실행했을 때 (성공·실패 모두) | `ts`, `image`, `image_tag`, `from_image_tag`, `alembic_head`, `result`(`success` / `failed_reverted`), `by`, `reason` |

- `alembic_head` 는 그 시점 **DB 에 적용된** 마이그레이션 리비전이다.
- 실패한 배포는 기록하지 않는다. 롤백 대상은 "한 번이라도 정상 동작이 확인된 이미지"로 한정된다.
- 검사에서 거부된 롤백(아래 2·3)은 아무것도 바꾸지 않으므로 기록하지 않는다.

## 롤백이 하는 일

1. **이력 확인** — `deploy` 기록이 있는 태그만 허용한다. 없으면 종료 코드 `2`.
2. **같은 이미지 확인** — 이미 그 태그가 실행 중이면 종료 코드 `2`.
3. **마이그레이션 보호** — 대상 태그가 배포될 때의 `alembic_head` 와 지금 DB 리비전이 다르면 거부한다(종료 코드 `3`). 롤백은 코드만 되돌리고 스키마는 되돌리지 않으므로, 대상 코드가 지금 스키마와 맞지 않을 수 있다. 이때는 사람이 판단한다 (`alembic downgrade` 는 데이터 손실 위험이 있어 자동으로 하지 않는다).
4. **교체** — 이미지를 받고(서버에 이미 있으면 Docker Hub 접속 실패도 무시), `.env` 의 `APP_IMAGE` 만 바꿔 `docker compose up -d --no-deps fastapi-app`.
5. **헬스 체크** — `/healthz` 를 2초 간격 15회(30초) 확인한다. 실패하면 **원래 이미지로 되돌리고** 종료 코드 `1`.
6. **이력 기록** — 결과를 `rollback` 줄로 남긴다.

`--dry-run` 은 1~3 만 하고 끝낸다. 실행 전 미리보기와 승인 화면(#30)에 쓴다.

배포와 롤백은 같은 잠금 파일(`.deploy.lock`)을 쓴다. 한쪽이 진행 중이면 다른 쪽은 기다린다(롤백은 최대 300초, `LOCK_WAIT` 로 조정).

## ⚠️ 롤백은 다음 배포까지만 유지된다

Jenkins 는 배포할 때마다 `.env` 를 Credentials 에서 새로 만든다. **롤백한 뒤 `deploy` 브랜치에 push 하면 문제가 된 코드가 그대로 다시 배포된다.**

롤백 후에는:
1. 원인 커밋을 고치거나 revert 한 PR 을 `main` 에 merge 한다.
2. 그 수정이 들어간 `main` 을 `deploy` 로 릴리스한다.

수정이 준비될 때까지 `deploy` 브랜치 릴리스를 멈추도록 팀에 알린다.

## 종료 코드

| 코드 | 의미 |
| --- | --- |
| 0 | 성공 (`--dry-run` 은 검사 통과) |
| 1 | 실행 실패 — 잠금 대기 초과, 이미지 없음, 교체·헬스 체크 실패(원래 이미지로 복귀함) |
| 2 | 잘못된 사용 — 이력에 없는 태그, 이미 실행 중인 태그 |
| 3 | 마이그레이션 보호로 거부 |

## 쿠버네티스 모드 (`DEPLOY_RUNTIME=k8s`)

Jenkins 는 `.env` 에 `DEPLOY_RUNTIME`(`compose` 또는 `k8s`)과 `K8S_NAMESPACE`(`snip-dev`, `snip-prod`)를 함께 기록합니다. `k8s` 이면 deployctl 이 docker compose 대신 kubectl 을 씁니다. 명령, 이력 형식, 마이그레이션 보호, 잠금은 compose 모드와 같습니다.

| 동작 | compose | k8s |
|---|---|---|
| 현재 이미지 | `.env` 의 `APP_IMAGE` | `deploy/snip-api` 의 `snip-api` 컨테이너 이미지 |
| 이미지 교체 | `docker compose up -d --no-deps fastapi-app` | `kubectl set image deploy/snip-api migrate=… snip-api=…` |
| 헬스 체크 | 컨테이너 안에서 `/healthz` 호출 | `kubectl rollout status` (readinessProbe 가 `/healthz` 확인) |
| DB 리비전 | `docker compose exec db psql …` | `kubectl exec snip-db-0 -c snip-db -- psql …` |

k8s 는 롤링 업데이트(`maxUnavailable: 0`)라서, 새 이미지가 Ready 가 되지 않으면 기존 Pod 가 계속 서비스하는 상태로 원래 이미지로 되돌립니다.
