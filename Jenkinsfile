// 브랜치별 배포 대상 (같은 팀 서버. runtime 으로 docker compose / 쿠버네티스를 고른다)
//   deploy → 운영(prod): 포트 8000, ~/snip-backend,     compose 프로젝트 snip      (기존 DB 사용)
//   main   → 개발(dev):  포트 8888, ~/snip-backend-dev, k8s namespace snip-dev   (별도 DB)
//   runtime 'k8s' 는 ops/k8s/app 매니페스트가 클러스터에 적용되어 있어야 한다 (ops/k8s/README.md).
//   demo/* → 시연(demo): Build · Test 까지만 실행 (Push · Deploy 없음). 일부러 실패시키는 시연용이며 main 에 머지하지 않는다.
// Build · Test 가 실패하면 ci.log 를 Claude API 로 분석해 Discord 로 보고한다 (ci/README.md, #36)
// 그 뒤 단계(SonarQube · Quality Gate · Push · Deploy)가 실패하면 AI 분석 없이 단계 · 로그 끝만 알린다 (#139)
def TARGETS = [
    'deploy': [name: 'prod', port: '8000', project: 'snip',     dir: 'snip-backend',     envCredential: 'snip-backend-env',     runtime: 'k8s'    ],
    'main'  : [name: 'dev',  port: '8888', project: 'snip-dev', dir: 'snip-backend-dev', envCredential: 'snip-backend-env-dev', runtime: 'k8s'],
]
def DEMO_TARGET = [name: 'demo', port: '0', project: 'none', dir: 'none', envCredential: 'none', runtime: 'none']

pipeline {
    agent any

    // 브랜치 push 시 GitHub Webhook으로 실행 (Job: Pipeline script from SCM)
    // 웹훅이 끊겨도 dev 는 5분마다 GitHub 변경을 확인해 빌드 (#148). 운영 잡은 빈 값 → 폴링 없음
    //   트리거는 이 Jenkinsfile 로 빌드가 한 번 돈 뒤 잡에 등록된다
    triggers {
        githubPush()
        pollSCM(env.JOB_NAME == 'snip-backend-dev' ? 'H/5 * * * *' : '')
    }

    environment {
        DOCKERHUB_CREDENTIALS = 'dockerhub-credentials'
        IMAGE_NAME  = 'hjkim18/snip-backend'   // [본인 DockerHub Username]/[이미지명]
        // 팀 서버 접속 정보(user@host)는 Jenkins Credentials(Secret text, id: team-server-target)에서 주입
        // IMAGE_TAG, DEPLOY_* 는 'Resolve target' 단계에서 브랜치에 따라 정해진다.
    }

    options {
        timeout(time: 20, unit: 'MINUTES')
        disableConcurrentBuilds()
    }

    stages {
        stage('Resolve target') {
            steps {
                script {
                    // 이전 빌드의 로그가 섞이지 않게 비운다 (Build · Test 출력은 ci.log 에 모은다)
                    sh 'rm -f ci.log ci-failure.log ci.passed analysis.json junit.xml deploy.log'

                    def branch = (env.GIT_BRANCH ?: '').replaceFirst('^origin/', '')
                    def t = TARGETS[branch]
                    if (t == null && branch.startsWith('demo/')) {
                        t = DEMO_TARGET
                    }
                    if (t == null) {
                        error("배포 대상이 아닌 브랜치입니다: '${env.GIT_BRANCH}' (가능: ${TARGETS.keySet()}, demo/*)")
                    }
                    env.CI_BRANCH         = branch
                    env.DEPLOY_ENV        = t.name
                    env.DEPLOY_PORT       = t.port
                    env.DEPLOY_PROJECT    = t.project
                    env.DEPLOY_DIR        = t.dir
                    env.DEPLOY_ENV_CREDENTIAL = t.envCredential
                    env.DEPLOY_RUNTIME    = t.runtime
                    env.K8S_NAMESPACE     = "snip-${t.name}"
                    // 빌드번호 태그 (환경 접두사로 dev/prod 이미지가 섞이지 않게, 롤백 시 추적 가능)
                    env.IMAGE_TAG         = "${t.name}-${env.BUILD_NUMBER}"
                    currentBuild.displayName = "#${env.BUILD_NUMBER} ${t.name} (${branch})"
                    echo "배포 대상: ${t.name} → 팀 서버 포트 ${t.port}, ~/${t.dir} (${t.runtime})"

                    // 웹훅 대신 폴링(pollSCM)으로 시작한 빌드면 웹훅 점검을 알린다 (#148).
                    // GitHub push 로 시작한 빌드도 SCM 변경 원인에 속할 수 있어 두 원인을 나눠 본다.
                    // 알림 실패는 빌드에 영향 없음.
                    def scmCauses  = currentBuild.getBuildCauses('hudson.triggers.SCMTrigger$SCMTriggerCause')
                    def pushCauses = currentBuild.getBuildCauses('com.cloudbees.jenkins.GitHubPushCause')
                    if (scmCauses && !pushCauses) {
                        echo '웹훅 대신 폴링으로 시작한 빌드입니다. Discord 로 웹훅 점검을 알립니다.'
                        try {
                            withCredentials([string(credentialsId: 'discord-ci-webhook', variable: 'DISCORD_WEBHOOK_URL')]) {
                                sh 'bash ci/run_poll_notify.sh || echo "폴링 시작 알림을 보내지 못했습니다 (빌드에는 영향 없음)"'
                            }
                        } catch (err) {
                            echo "폴링 시작 알림 오류 (빌드에는 영향 없음): ${err}"
                        }
                    }
                }
            }
        }

        stage('Build') {
            steps {
                // --pull: 베이스 이미지(python:3.13-slim)의 최신 보안 패치를 항상 반영
                // 출력은 ci.log 에도 남긴다. pipefail 이 없으면 docker build 가 실패해도 tee 의 성공 코드로 가려진다.
                sh '''#!/bin/bash
set -euo pipefail
echo "===== [Build] docker build =====" >> ci.log
docker build --pull -t "$IMAGE_NAME:$IMAGE_TAG" . 2>&1 | tee -a ci.log
'''
            }
        }

        stage('Test') {
            steps {
                // 배포할 이미지 그대로 pytest 실행. 실패하면 Push·Deploy 로 넘어가지 않는다.
                // 운영 이미지에는 tests/ 가 없으므로(.dockerignore) 임시 컨테이너에 복사해 넣는다.
                // docs/api/openapi.yaml 도 함께 넣는다 (스펙-코드 일치 테스트가 읽음).
                // (Jenkins 가 컨테이너일 때 경로가 어긋나는 -v 마운트 대신 docker cp 사용)
                // 커버리지 결과(coverage.xml)는 SonarQube 가 읽을 수 있게 작업 폴더로 꺼내 온다.
                // (/app 은 root 소유라 쓰기가 안 되므로 결과 파일은 /tmp 에 만든다)
                // 출력은 ci.log 에도 남긴다. 통과하면 ci.passed 를 만들어, 뒤 단계(Push · Deploy) 실패는 AI 분석 대상에서 뺀다.
                // (뒤 단계 실패는 AI 분석 없이 알림만 보낸다. post failure, #139)
                // 테스트별 결과(junit.xml)도 꺼내 온다. 실패하면 AI 분석이 로그 대신 실패 테스트별 traceback 을 읽는다.
                // 테스트 DB 는 빌드마다 새로 띄우는 Postgres (운영과 같은 postgres:16, 데이터는 메모리에만) (#46).
                // 빌드 전용 네트워크로 pytest 컨테이너와 연결하고, 성공 · 실패와 관계없이 모두 지운다.
                sh '''#!/bin/bash
                    set -o pipefail
                    echo "===== [Test] pytest =====" >> ci.log
                    name=$(printf 'snip-test-%s' "$BUILD_TAG" | tr -c 'A-Za-z0-9_.-' '-')
                    net="$name-net"; db="$name-db"; cid=""
                    cleanup() {
                        docker rm -f $cid "$db" >/dev/null 2>&1 || true
                        docker network rm "$net" >/dev/null 2>&1 || true
                    }
                    trap cleanup EXIT

                    docker network create "$net" >/dev/null
                    docker run -d --name "$db" --network "$net" --tmpfs /var/lib/postgresql/data \
                        -e POSTGRES_USER=snip -e POSTGRES_PASSWORD=snip -e POSTGRES_DB=snip_test \
                        postgres:16 >/dev/null
                    # TCP 로 확인해야 이미지 초기화 중(소켓만 열린 상태)을 준비 완료로 착각하지 않는다
                    ready=""
                    for i in $(seq 1 30); do
                        if docker exec "$db" pg_isready -q -h 127.0.0.1 -U snip -d snip_test; then
                            ready=1; break
                        fi
                        sleep 1
                    done
                    if [ -z "$ready" ]; then
                        docker logs --tail 30 "$db" 2>&1 | tee -a ci.log
                        echo "[Test] 테스트 DB(postgres:16) 가 30초 안에 준비되지 않았습니다" | tee -a ci.log
                        exit 1
                    fi

                    cid=$(docker create --network "$net" \
                          -e TEST_DATABASE_URL="postgresql://snip:snip@$db:5432/snip_test" \
                          -e COVERAGE_FILE=/tmp/.coverage "$IMAGE_NAME:$IMAGE_TAG" \
                          python -m pytest -q -p no:cacheprovider --cov=app --cov-report=xml:/tmp/coverage.xml \
                          --junitxml=/tmp/junit.xml)
                    docker cp tests "$cid":/app/tests
                    docker cp docs "$cid":/app/docs
                    rc=0
                    docker start -a "$cid" 2>&1 | tee -a ci.log || rc=$?
                    docker cp "$cid":/tmp/coverage.xml coverage.xml || echo "coverage.xml 을 가져오지 못했습니다"
                    # OOM 등으로 pytest 가 끝까지 못 돌면 junit.xml 이 없다. 그때 AI 분석은 로그만 읽는다.
                    docker cp "$cid":/tmp/junit.xml junit.xml 2>/dev/null || echo "junit.xml 을 가져오지 못했습니다"
                    if [ "$rc" -eq 0 ]; then
                        touch ci.passed
                    else
                        # 종료 코드와 메모리 부족 여부를 남겨, 테스트 실패와 컨테이너 문제(OOM 등)를 구분할 수 있게 한다
                        echo "[Test] pytest 컨테이너 종료 코드: $rc, OOMKilled: $(docker inspect -f '{{.State.OOMKilled}}' "$cid" 2>/dev/null || echo unknown)" | tee -a ci.log
                    fi
                    exit $rc
                '''
            }
        }

        // 정적 분석은 개발(main) 빌드에서만 실행한다.
        // SonarQube Community 는 프로젝트당 브랜치 하나의 결과만 보관하므로, 두 브랜치를 모두 분석하면 이력이 섞인다.
        stage('SonarQube Analysis') {
            when { expression { env.DEPLOY_ENV == 'dev' } }
            steps {
                script {
                    env.CI_FAILED_STAGE = 'SonarQube Analysis'   // 실패 알림에 쓸 단계 이름 (#139)
                    // 'sonar', 'sonarqube' 는 Jenkins 관리 → Tools / System 에 등록한 이름
                    def scannerHome = tool 'sonar'
                    // 서버 URL·토큰은 withSonarQubeEnv 가 주입 (콘솔 로그에서도 마스킹)
                    // projectKey·sources·coverage 경로는 sonar-project.properties 에서 읽음
                    withSonarQubeEnv('sonarqube') {
                        sh "${scannerHome}/bin/sonar-scanner"
                    }
                }
            }
        }

        stage('Quality Gate') {
            when { expression { env.DEPLOY_ENV == 'dev' } }
            steps {
                // SonarQube 가 웹훅으로 결과를 알려줄 때까지 대기.
                // abortPipeline: false → 기준 미달이어도 배포는 진행 (결과만 기록). true 로 바꾸면 배포를 막는다.
                script { env.CI_FAILED_STAGE = 'Quality Gate' }
                timeout(time: 5, unit: 'MINUTES') {
                    waitForQualityGate abortPipeline: false
                }
            }
        }

        // 시연 브랜치(demo/*)에서는 Push · Deploy 를 건너뛴다.
        stage('Push') {
            when { expression { env.DEPLOY_ENV != 'demo' } }
            steps {
                script {
                    env.CI_FAILED_STAGE = 'Push'
                    docker.withRegistry('https://index.docker.io/v1/', DOCKERHUB_CREDENTIALS) {
                        def img = docker.image("${IMAGE_NAME}:${env.IMAGE_TAG}")
                        img.push()                   // :dev-빌드번호 / :prod-빌드번호
                        if (env.DEPLOY_ENV == 'prod') {
                            img.push('latest')       // :latest 는 운영 배포만 가리킨다
                        }
                    }
                }
            }
        }

        stage('Deploy') {
            when { expression { env.DEPLOY_ENV != 'demo' } }
            steps {
                script { env.CI_FAILED_STAGE = 'Deploy' }
                // .env와 팀 서버 접속 정보는 Jenkins Credentials에서만 관리 (빌드 로그에는 **** 로 마스킹)
                // 출력은 deploy.log 에도 남긴다. 실패하면 끝 50줄을 Discord 로 보낸다 (#139).
                // pipefail 이 없으면 배포가 실패해도 tee 의 성공 코드로 가려진다.
                // (bash 로 실행하므로 Jenkins 기본 sh -x 명령 출력이 없다 → deploy.log 에 비밀값이 든 명령줄이 남지 않음)
                withCredentials([
                    file(credentialsId: env.DEPLOY_ENV_CREDENTIAL, variable: 'ENV_FILE'),
                    string(credentialsId: 'team-server-target', variable: 'REMOTE'),
                    string(credentialsId: 'anthropic-api-key', variable: 'ANTHROPIC_API_KEY')
                ]) {
                    sshagent(credentials: ['admin']) {
                        sh '''#!/bin/bash
set -euo pipefail
{
# compose 파일·배포 도구와 .env(+ 이번 배포의 이미지·포트·프로젝트 이름)를 팀 서버로 전송
# deployctl.sh: 배포 이력 기록 · 롤백 (ops/scripts/README.md)
ssh "$REMOTE" "mkdir -p ${DEPLOY_DIR}"
scp docker-compose.yml "$REMOTE:${DEPLOY_DIR}/docker-compose.yml"
scp ops/scripts/deployctl.sh "$REMOTE:${DEPLOY_DIR}/deployctl.sh"
ssh "$REMOTE" "chmod 755 ${DEPLOY_DIR}/deployctl.sh"
{
  cat "$ENV_FILE"; echo
  echo "ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}"
  echo "APP_IMAGE=${IMAGE_NAME}:${IMAGE_TAG}"
  echo "APP_PORT=${DEPLOY_PORT}"
  echo "COMPOSE_PROJECT_NAME=${DEPLOY_PROJECT}"
  echo "DEPLOY_RUNTIME=${DEPLOY_RUNTIME}"
  echo "K8S_NAMESPACE=${K8S_NAMESPACE}"
  echo "DEPLOY_ENV=${DEPLOY_ENV}"            # prod / dev. 트레이스의 환경 구분 (app/core/tracing.py)
} | ssh "$REMOTE" "umask 077 && cat > ${DEPLOY_DIR}/.env"

# 원격 스크립트는 stdin 으로 전달되므로, stdin 을 읽는 명령이 뒤쪽 스크립트를 삼키지 않도록
# 전체를 { } 로 감싼다 (bash 가 블록 전체를 먼저 읽은 뒤 실행). 블록 끝까지 못 가면 실패로 처리.
ssh "$REMOTE" "DEPLOY_DIR='${DEPLOY_DIR}' GIT_COMMIT='${GIT_COMMIT}' BUILD_NUMBER='${BUILD_NUMBER}' bash -se" <<'ENDSSH'
{
set -euo pipefail
cd "$DEPLOY_DIR"

# 롤백(deployctl.sh rollback)과 동시에 돌지 않도록 같은 잠금 파일을 쓴다
exec 9>.deploy.lock
flock -w 600 9 || { echo "다른 배포·롤백이 진행 중입니다."; exit 1; }

IMAGE=$(grep '^APP_IMAGE=' .env | tail -n1 | cut -d= -f2-)
RUNTIME=$(grep '^DEPLOY_RUNTIME=' .env | tail -n1 | cut -d= -f2-)

if [ "$RUNTIME" = k8s ]; then
  NS=$(grep '^K8S_NAMESPACE=' .env | tail -n1 | cut -d= -f2-)
  # 1) .env 로 Secret snip-env 갱신 (배포 전용 키는 뺀다). 새 Pod 가 새 값을 읽는다.
  grep -E '^[A-Z_][A-Z0-9_]*=' .env \
    | grep -vE '^(APP_IMAGE|APP_PORT|COMPOSE_PROJECT_NAME|DEPLOY_RUNTIME|K8S_NAMESPACE)=' > .env.k8s
  kubectl -n "$NS" create secret generic snip-env --from-env-file=.env.k8s --dry-run=client -o yaml \
    | kubectl apply -f -
  rm -f .env.k8s
  # 2) 이미지 교체. 마이그레이션은 initContainer(migrate) 가, 헬스 체크는 readinessProbe(/healthz) 가 맡는다.
  #    롤링 업데이트(maxUnavailable 0): 새 Pod 가 Ready 가 되어야 기존 Pod 가 내려간다.
  #    api 가 먼저다: api 의 migrate 가 DB 스키마를 올린 뒤에 click-writer(같은 이미지)를 바꾼다.
  #    api 는 Pod 4개를 하나씩 교체하므로 시간을 넉넉히 준다.
  kubectl -n "$NS" set image deploy/snip-api migrate="$IMAGE" snip-api="$IMAGE"
  if kubectl -n "$NS" rollout status deploy/snip-api --timeout=420s; then
    # 클릭 Write-behind 저장 작업자 (ops/k8s/app/base/click-writer.yaml). 없는 환경이면 건너뛴다.
    if kubectl -n "$NS" get deploy/snip-click-writer >/dev/null 2>&1; then
      kubectl -n "$NS" set image deploy/snip-click-writer click-writer="$IMAGE"
      if ! kubectl -n "$NS" rollout status deploy/snip-click-writer --timeout=180s; then
        echo "경고: click-writer 롤아웃 실패. 되돌립니다 (클릭은 Stream 에 쌓여 있다가 저장된다)."
        kubectl -n "$NS" logs deploy/snip-click-writer --tail 50 || true
        kubectl -n "$NS" rollout undo deploy/snip-click-writer || true
      fi
    fi
    ./deployctl.sh record-deploy "$IMAGE" "$GIT_COMMIT" "$BUILD_NUMBER" < /dev/null \
      || echo "경고: 배포 이력을 기록하지 못했습니다."
    kubectl -n "$NS" get pods -l 'app.kubernetes.io/name in (snip-api,snip-click-writer)' -o wide
    exit 0
  fi
  echo "롤아웃 실패. 이전 ReplicaSet 으로 되돌립니다 (기존 Pod 는 계속 서비스 중)."
  # 실패한 새 Pod(가장 최근에 생긴 Pod)의 로그를 남긴다. deploy/snip-api 로 고르면 기존 정상 Pod 가
  # 걸려 원인 대신 /healthz 접근 로그만 남는다 (#139). 앱 → migrate 순서: 알림은 로그 끝 50줄을 보낸다.
  NEW_POD=$(kubectl -n "$NS" get pods -l app.kubernetes.io/name=snip-api \
    --sort-by=.metadata.creationTimestamp -o name | tail -n1) || NEW_POD=""   # 실패해도 되돌리기는 계속
  if [ -n "$NEW_POD" ]; then
    echo "실패한 새 Pod: $NEW_POD"
    kubectl -n "$NS" logs "$NEW_POD" -c snip-api --tail 15 2>/dev/null || true
    echo "--- migrate (initContainer) ---"
    kubectl -n "$NS" logs "$NEW_POD" -c migrate --previous --tail 30 2>/dev/null \
      || kubectl -n "$NS" logs "$NEW_POD" -c migrate --tail 30 || true
  fi
  kubectl -n "$NS" rollout undo deploy/snip-api
  kubectl -n "$NS" rollout status deploy/snip-api --timeout=120s || true
  exit 1
fi

docker pull "$IMAGE"

# 1) DB 기동 (healthy 될 때까지 대기)  2) 마이그레이션  3) 앱 교체
docker compose up -d --wait db
docker compose run --rm -T fastapi-app alembic upgrade head < /dev/null
docker compose up -d --no-deps fastapi-app

# 헬스 체크 (컨테이너 이름 대신 compose 서비스 이름으로 접근)
for i in $(seq 1 15); do
  if docker compose exec -T fastapi-app python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')" < /dev/null; then
    # 성공한 배포만 이력에 남긴다 (롤백 대상 후보). 기록 실패는 배포 실패로 보지 않는다.
    ./deployctl.sh record-deploy "$IMAGE" "$GIT_COMMIT" "$BUILD_NUMBER" < /dev/null \
      || echo "경고: 배포 이력을 기록하지 못했습니다."
    docker image prune -f
    docker compose ps
    exit 0
  fi
  sleep 2
done
docker compose logs --tail 50 fastapi-app
exit 1
}
exit 1
ENDSSH
} 2>&1 | tee -a deploy.log
'''
                    }
                }
            }
        }
    }

    post {
        always {
            // Jenkins 서버에 쌓이는 이미지 정리
            sh 'docker rmi "${IMAGE_NAME}:${IMAGE_TAG}" 2>/dev/null || true'
            sh 'if [ "${DEPLOY_ENV:-}" = prod ]; then docker rmi "${IMAGE_NAME}:latest" 2>/dev/null || true; fi'
            sh 'docker image prune -f || true'
            echo 'Docker Hub 기반 배포 파이프라인 실행 완료.'
        }
        // Build · Test 가 실패하면 Claude API 로 원인을 분석해 Discord 로 보고한다 (ci/README.md, #36).
        // Build · Test 를 통과한 뒤 단계가 실패하면 AI 분석 없이 실패 단계 · 로그 끝 50줄만 알린다 (#139).
        // 분석·보고가 실패해도 빌드 결과(실패)는 바뀌지 않는다.
        failure {
            script {
                if (!fileExists('ci.log')) {
                    echo 'AI 실패 분석 건너뜀: Build 이전 단계에서 실패했습니다.'
                    return
                }
                if (fileExists('ci.passed')) {
                    // #36 설계: 이 경우 AI 분석은 하지 않는다 (코드 · 테스트 실패 분석이 목적). 알림만 보낸다.
                    echo "AI 실패 분석 건너뜀: Build · Test 는 통과했고 ${env.CI_FAILED_STAGE ?: '이후'} 단계에서 실패했습니다. 알림만 보냅니다."
                    try {
                        withCredentials([
                            string(credentialsId: 'discord-ci-webhook', variable: 'DISCORD_WEBHOOK_URL'),
                            string(credentialsId: 'team-server-target', variable: 'REMOTE')
                        ]) {
                            // ssh 오류 메시지에 섞일 수 있는 서버 주소(user@host, host)를 로그에서 가린다.
                            // bash 로 실행해 sh -x 명령 출력을 끈다 (host 만 따로 떼면 Jenkins 마스킹이 안 걸림)
                            sh '''#!/bin/bash
export REMOTE_HOST="${REMOTE#*@}"
export CI_REDACT_ENV=REMOTE,REMOTE_HOST
bash ci/run_stage_notify.sh "${CI_FAILED_STAGE:-알 수 없음}" deploy.log \
  || echo "단계 실패 알림을 보내지 못했습니다 (빌드 결과에는 영향 없음)"
'''
                        }
                    } catch (err) {
                        echo "단계 실패 알림 오류 (빌드 결과에는 영향 없음): ${err}"
                    }
                    return
                }
                try {
                    withCredentials([
                        string(credentialsId: 'anthropic-api-key', variable: 'ANTHROPIC_API_KEY'),
                        string(credentialsId: 'discord-ci-webhook', variable: 'DISCORD_WEBHOOK_URL')
                    ]) {
                        // 분석 컨테이너 실행은 ci/run_analysis.sh 가 맡는다.
                        // 분석·보고가 실패해도 메시지만 남기고, 빌드 결과(실패)는 바꾸지 않는다.
                        sh 'bash ci/run_analysis.sh ci.log || echo "AI 실패 분석을 보내지 못했습니다 (빌드 결과에는 영향 없음)"'
                    }
                    archiveArtifacts artifacts: 'analysis.json, junit.xml', allowEmptyArchive: true
                } catch (err) {
                    echo "AI 실패 분석 단계 오류 (빌드 결과에는 영향 없음): ${err}"
                }
            }
        }
    }
}
