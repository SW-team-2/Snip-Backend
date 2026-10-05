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

        stage('Check submodule') {
            steps {
                // DB 모델은 2gether 서브모듈에서 읽으므로, 없으면 앱이 import 단계에서 죽는다.
                // Job 설정의 Advanced sub-modules behaviours → Recursively update submodules 필요
                sh '''
                    test -f external/2gether/app/models.py || {
                        echo "external/2gether 서브모듈이 없습니다. Jenkins Job의 submodule 설정을 확인하세요."
                        exit 1
                    }
                '''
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

# compose 파일과 .env(+ 이번 배포의 이미지·포트·프로젝트 이름)를 팀 서버로 전송
ssh "$REMOTE" "mkdir -p ${DEPLOY_DIR}"
scp docker-compose.yml "$REMOTE:${DEPLOY_DIR}/docker-compose.yml"
{
  cat "$ENV_FILE"; echo
  echo "APP_IMAGE=${IMAGE_NAME}:${IMAGE_TAG}"
  echo "APP_PORT=${DEPLOY_PORT}"
  echo "COMPOSE_PROJECT_NAME=${DEPLOY_PROJECT}"
} | ssh "$REMOTE" "umask 077 && cat > ${DEPLOY_DIR}/.env"

# 원격 스크립트는 stdin 으로 전달되므로, stdin 을 읽는 명령이 뒤쪽 스크립트를 삼키지 않도록
# 전체를 { } 로 감싼다 (bash 가 블록 전체를 먼저 읽은 뒤 실행). 블록 끝까지 못 가면 실패로 처리.
ssh "$REMOTE" "DEPLOY_DIR='${DEPLOY_DIR}' bash -se" <<'ENDSSH'
{
set -euo pipefail
cd "$DEPLOY_DIR"

IMAGE=$(grep '^APP_IMAGE=' .env | tail -n1 | cut -d= -f2-)
docker pull "$IMAGE"

# 1) DB 기동 (healthy 될 때까지 대기)  2) 마이그레이션  3) 앱 교체
docker compose up -d --wait db
docker compose run --rm -T fastapi-app alembic upgrade head < /dev/null
docker compose up -d --no-deps fastapi-app

# 헬스 체크 (컨테이너 이름 대신 compose 서비스 이름으로 접근)
for i in $(seq 1 15); do
  if docker compose exec -T fastapi-app python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')" < /dev/null; then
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
