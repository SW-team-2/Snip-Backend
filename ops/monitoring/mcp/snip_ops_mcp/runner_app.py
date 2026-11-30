"""롤백 실행 서버(snip-ops-runner)를 Streamable HTTP 로 띄운다 (#30). 모든 요청에 Bearer 토큰이 필요하다.

환경변수
  RUNNER_TOKEN_FILE        에이전트 → 실행 서버 토큰 (기본 /run/secrets/ops_runner_token). 32자 이상
  ROLLBACK_SECRET_FILE     승인 토큰 서명 키 (기본 /run/secrets/ops_rollback_secret). 32자 이상
  DEPLOYCTL                deployctl.sh 절대 경로. 호스트와 같은 경로로 마운트한다 (필수)
  NONCE_FILE               사용한 승인 토큰 기록 (기본 /data/used-approvals.jsonl)
  ROLLBACK_TIMEOUT_SECONDS 결과를 기다리는 최대 시간 (기본 600)
  ROLLBACK_LOCK_WAIT       다른 배포·롤백을 기다리는 최대 초 (기본 60, deployctl.sh 의 LOCK_WAIT)
"""

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import uvicorn
from starlette.types import ASGIApp

from snip_ops_mcp.app import BearerAuthMiddleware, load_token
from snip_ops_mcp.approval import NonceStore
from snip_ops_mcp.runner import Deployctl, build_runner_server

log = logging.getLogger("snip_ops_mcp.runner")


def create_runner_app(token: str, deployctl: Deployctl, secret: bytes, nonces: NonceStore) -> ASGIApp:
    server = build_runner_server(deployctl, secret, nonces, hidden=[token])
    mcp_app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    return BearerAuthMiddleware(mcp_app, token)


def deploy_runtime(deploy_dir: Path) -> str:
    """배포 폴더 .env 의 DEPLOY_RUNTIME (없으면 compose). deployctl.sh 와 같은 기준이다."""
    try:
        lines = (deploy_dir / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return "compose"
    for line in lines:
        if line.startswith("DEPLOY_RUNTIME="):
            return line.split("=", 1)[1].strip().strip("\"'") or "compose"
    return "compose"


def preflight(script: str, nonce_file: str) -> list[str]:
    """시작 전에 권한·경로를 확인한다. 문제를 모두 모아서 돌려준다 (실제 롤백 때 처음 알게 되지 않도록)."""
    problems: list[str] = []
    path = Path(script)
    if not script or not path.is_absolute():
        return ["DEPLOYCTL 에 deployctl.sh 의 절대 경로를 지정해야 합니다 (호스트와 같은 경로)"]
    if not path.is_file():
        problems.append(f"deployctl.sh 가 없습니다: {script} (배포 폴더 마운트 확인)")
    elif not os.access(path, os.X_OK):
        problems.append(f"deployctl.sh 실행 권한이 없습니다: {script}")
    deploy_dir = path.parent
    if deploy_dir.is_dir() and not os.access(deploy_dir, os.W_OK):
        problems.append(
            f"배포 폴더에 쓸 수 없습니다: {deploy_dir} "
            "(OPS_RUNNER_UID/GID 가 배포 폴더 소유자와 같아야 .env · 이력을 고칠 수 있습니다)"
        )
    nonce_dir = Path(nonce_file).parent
    if not os.access(nonce_dir, os.W_OK):
        problems.append(f"승인 기록 폴더에 쓸 수 없습니다: {nonce_dir}")
    runtime = deploy_runtime(deploy_dir)
    if runtime == "k8s":
        # 쿠버네티스 모드에서는 docker.sock 을 마운트하지 않는다. kubectl 만 확인한다.
        if not os.environ.get("KUBECONFIG", "").strip():
            problems.append("배포 폴더 .env 가 DEPLOY_RUNTIME=k8s 인데 KUBECONFIG 가 없습니다")
    elif shutil.which("docker") is None:
        problems.append("docker CLI 가 없습니다 (이미지 빌드 확인)")
    else:
        try:
            subprocess.run(
                ["docker", "version", "--format", "{{.Server.Version}}"],
                check=True,
                capture_output=True,
                timeout=10,
            )
        except (subprocess.SubprocessError, OSError):
            problems.append(
                "Docker 데몬에 접근하지 못했습니다 (compose 모드: docker.sock 마운트와 DOCKER_GID 확인)"
            )
    # 쿠버네티스 모드(배포 폴더 .env 의 DEPLOY_RUNTIME=k8s)에서 deployctl.sh 는 kubectl 을 쓴다.
    # KUBECONFIG 를 주면 kubectl 과 권한(snip-api Deployment 조회)까지 확인한다.
    kubeconfig = os.environ.get("KUBECONFIG", "").strip()
    if kubeconfig:
        namespace = os.environ.get("K8S_NAMESPACE", "snip-prod")
        if shutil.which("kubectl") is None:
            problems.append("kubectl 이 없습니다 (호스트 /usr/bin/kubectl 마운트 확인)")
        elif not Path(kubeconfig).is_file():
            problems.append(f"KUBECONFIG 파일이 없습니다: {kubeconfig}")
        else:
            try:
                subprocess.run(
                    ["kubectl", "-n", namespace, "get", "deploy/snip-api", "-o", "name"],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
            except (subprocess.SubprocessError, OSError):
                problems.append(
                    f"kubectl 로 {namespace}/snip-api 를 조회하지 못했습니다 "
                    "(kubeconfig · ServiceAccount 권한 확인: ops/k8s/ops-access)"
                )
    return problems


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    script = os.environ.get("DEPLOYCTL", "").strip()
    nonce_file = os.environ.get("NONCE_FILE", "/data/used-approvals.jsonl")
    problems = preflight(script, nonce_file)
    if problems:
        raise SystemExit("설정 오류로 시작하지 않습니다:\n" + "\n".join(problems))

    token = load_token(os.environ.get("RUNNER_TOKEN_FILE", "/run/secrets/ops_runner_token"))
    secret = load_token(os.environ.get("ROLLBACK_SECRET_FILE", "/run/secrets/ops_rollback_secret"))
    deployctl = Deployctl(
        script,
        timeout_seconds=float(os.environ.get("ROLLBACK_TIMEOUT_SECONDS", "600")),
        lock_wait_seconds=int(os.environ.get("ROLLBACK_LOCK_WAIT", "60")),
    )
    app = create_runner_app(token, deployctl, secret.encode(), NonceStore(Path(nonce_file)))
    log.info("rollback runner ready: deployctl=%s", script)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
