pipeline {
    agent any

    // main 브랜치 push 시 GitHub Webhook으로 실행 (Job: Pipeline script from SCM, Branch */main)
    triggers { githubPush() }

    environment {
        DOCKERHUB_CREDENTIALS = 'dockerhub-credentials'
        IMAGE_NAME  = 'hjkim18/snip-backend'   // [본인 DockerHub Username]/[이미지명]
        IMAGE_TAG   = "${env.BUILD_NUMBER}"   // 빌드번호 태그 (어떤 빌드가 배포됐는지 추적·롤백 가능)
        // 팀 서버 접속 정보(user@host)는 Jenkins Credentials(Secret text, id: team-server-target)에서 주입
        DEPLOY_DIR  = 'snip-backend'   // 팀 서버의 ~/snip-backend (docker-compose.yml, .env 위치)
    }

    options {
        timeout(time: 20, unit: 'MINUTES')
        disableConcurrentBuilds()
    }

    stages {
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
                    docker.build("${IMAGE_NAME}:${IMAGE_TAG}", "--pull .")
                }
            }
        }

        stage('Push') {
            steps {
                script {
                    docker.withRegistry('https://index.docker.io/v1/', DOCKERHUB_CREDENTIALS) {
                        def img = docker.image("${IMAGE_NAME}:${IMAGE_TAG}")
                        img.push()          // :빌드번호
                        img.push('latest')  // :latest
                    }
                }
            }
        }

        stage('Deploy') {
            steps {
                // .env와 팀 서버 접속 정보는 Jenkins Credentials에서만 관리 (빌드 로그에는 **** 로 마스킹)
                withCredentials([
                    file(credentialsId: 'snip-backend-env', variable: 'ENV_FILE'),
                    string(credentialsId: 'team-server-target', variable: 'REMOTE')
                ]) {
                    sshagent(credentials: ['admin']) {
                        sh '''
set -eu

# compose 파일과 .env(+ 이번에 배포할 이미지)를 팀 서버로 전송
ssh "$REMOTE" "mkdir -p ${DEPLOY_DIR}"
scp docker-compose.yml "$REMOTE:${DEPLOY_DIR}/docker-compose.yml"
{ cat "$ENV_FILE"; echo; echo "APP_IMAGE=${IMAGE_NAME}:${IMAGE_TAG}"; } \
  | ssh "$REMOTE" "umask 077 && cat > ${DEPLOY_DIR}/.env"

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

# 헬스 체크
for i in $(seq 1 15); do
  if docker exec snip-api python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')"; then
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
            sh 'docker rmi "${IMAGE_NAME}:${IMAGE_TAG}" "${IMAGE_NAME}:latest" 2>/dev/null || true'
            sh 'docker image prune -f || true'
            echo 'Docker Hub 기반 배포 파이프라인 실행 완료.'
        }
    }
}
