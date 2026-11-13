// 브랜치별 배포 대상 (같은 팀 서버에 compose 프로젝트를 나눠서 띄운다)
//   deploy → 운영(prod): 포트 5001, ~/snip-backend,     compose 프로젝트 snip      (기존 DB 사용)
//   main   → 개발(dev):  포트 5003, ~/snip-backend-dev, compose 프로젝트 snip-dev  (별도 DB)
def TARGETS = [
    'deploy': [name: 'prod', port: '5001', project: 'snip',     dir: 'snip-backend',     envCredential: 'snip-backend-env'],
    'main'  : [name: 'dev',  port: '5003', project: 'snip-dev', dir: 'snip-backend-dev', envCredential: 'snip-backend-env-dev'],
]

pipeline {
    agent any

    // 브랜치 push 시 GitHub Webhook으로 실행 (Job: Pipeline script from SCM)
    triggers { githubPush() }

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
                    def branch = (env.GIT_BRANCH ?: '').replaceFirst('^origin/', '')
                    def t = TARGETS[branch]
                    if (t == null) {
                        error("배포 대상이 아닌 브랜치입니다: '${env.GIT_BRANCH}' (가능: ${TARGETS.keySet()})")
                    }
                    env.DEPLOY_ENV        = t.name
                    env.DEPLOY_PORT       = t.port
                    env.DEPLOY_PROJECT    = t.project
                    env.DEPLOY_DIR        = t.dir
                    env.DEPLOY_ENV_CREDENTIAL = t.envCredential
                    // 빌드번호 태그 (환경 접두사로 dev/prod 이미지가 섞이지 않게, 롤백 시 추적 가능)
                    env.IMAGE_TAG         = "${t.name}-${env.BUILD_NUMBER}"
                    currentBuild.displayName = "#${env.BUILD_NUMBER} ${t.name} (${branch})"
                    echo "배포 대상: ${t.name} → 팀 서버 포트 ${t.port}, ~/${t.dir}"
                }
            }
        }

        stage('Build') {
            steps {
                script {
                    // --pull: 베이스 이미지(python:3.13-slim)의 최신 보안 패치를 항상 반영
                    docker.build("${IMAGE_NAME}:${env.IMAGE_TAG}", "--pull .")
                }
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
                // 테스트 DB 는 빌드마다 새로 띄우는 Postgres (운영과 같은 버전, 데이터는 메모리에만).
                // 빌드 전용 네트워크로 연결하고, 성공·실패와 관계없이 모두 지운다.
                sh '''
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
                    [ -n "$ready" ] || { docker logs --tail 30 "$db"; echo "테스트 DB 가 준비되지 않았습니다"; exit 1; }

                    cid=$(docker create --network "$net" \
                          -e TEST_DATABASE_URL="postgresql://snip:snip@$db:5432/snip_test" \
                          -e COVERAGE_FILE=/tmp/.coverage "$IMAGE_NAME:$IMAGE_TAG" \
                          python -m pytest -q -p no:cacheprovider --cov=app --cov-report=xml:/tmp/coverage.xml)
                    docker cp tests "$cid":/app/tests
                    docker cp docs "$cid":/app/docs
                    rc=0
                    docker start -a "$cid" || rc=$?
                    docker cp "$cid":/tmp/coverage.xml coverage.xml || echo "coverage.xml 을 가져오지 못했습니다"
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
                timeout(time: 5, unit: 'MINUTES') {
                    waitForQualityGate abortPipeline: false
                }
            }
        }

        stage('Push') {
            steps {
                script {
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
            steps {
                // .env와 팀 서버 접속 정보는 Jenkins Credentials에서만 관리 (빌드 로그에는 **** 로 마스킹)
                withCredentials([
                    file(credentialsId: env.DEPLOY_ENV_CREDENTIAL, variable: 'ENV_FILE'),
                    string(credentialsId: 'team-server-target', variable: 'REMOTE')
                ]) {
                    sshagent(credentials: ['admin']) {
                        sh '''
set -eu

# compose 파일·배포 도구와 .env(+ 이번 배포의 이미지·포트·프로젝트 이름)를 팀 서버로 전송
# deployctl.sh: 배포 이력 기록 · 롤백 (ops/scripts/README.md)
ssh "$REMOTE" "mkdir -p ${DEPLOY_DIR}"
scp docker-compose.yml "$REMOTE:${DEPLOY_DIR}/docker-compose.yml"
scp ops/scripts/deployctl.sh "$REMOTE:${DEPLOY_DIR}/deployctl.sh"
ssh "$REMOTE" "chmod 755 ${DEPLOY_DIR}/deployctl.sh"
{
  cat "$ENV_FILE"; echo
  echo "APP_IMAGE=${IMAGE_NAME}:${IMAGE_TAG}"
  echo "APP_PORT=${DEPLOY_PORT}"
  echo "COMPOSE_PROJECT_NAME=${DEPLOY_PROJECT}"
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
    }
}
