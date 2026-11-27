#!/usr/bin/env bash
# kubeadm 단일 노드 클러스터 설치 (Snip 이전 0단계)
#
#   sudo bash ~/Snip-Backend/ops/k8s/cluster/install-kubeadm.sh
#
# 공용 서버라서 Docker 컨테이너를 보호하는 것이 최우선이다.
#  - containerd 재시작 전후로 실행 중인 Docker 컨테이너 수를 비교하고, 줄어들면 즉시 중단한다.
#  - 바꾸는 시스템 파일은 모두 BACKUP_DIR 에 백업한다 (롤백: uninstall-kubeadm.sh).
set -euo pipefail

K8S_MINOR=v1.37
CALICO_VER=v3.33.1
LOCAL_PATH_VER=v0.0.37
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKUP_DIR=/root/k8s-install-backup-$(date +%Y%m%d-%H%M%S)

log() { printf '\n\033[1;34m[k8s-install]\033[0m %s\n' "$*"; }
die() { printf '\n\033[1;31m[k8s-install] 중단:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "sudo 로 실행하세요: sudo bash $0"
TARGET_USER=${SUDO_USER:?sudo 로 실행해야 kubeconfig 를 사용자에게 줄 수 있습니다}
TARGET_HOME=$(getent passwd "$TARGET_USER" | cut -d: -f6)
[[ -d $TARGET_HOME ]] || die "사용자 홈 폴더를 찾지 못했습니다: $TARGET_USER"
command -v kubeadm >/dev/null && kubeadm version -o short >/dev/null 2>&1 && [[ -f /etc/kubernetes/admin.conf ]] \
  && die "이미 클러스터가 초기화되어 있습니다 (/etc/kubernetes/admin.conf)."

mkdir -p "$BACKUP_DIR"
DOCKER_BEFORE=$(docker ps -q | wc -l)
log "현재 실행 중인 Docker 컨테이너: ${DOCKER_BEFORE}개 (백업 폴더: $BACKUP_DIR)"
docker ps --format '{{.Names}}' | sort > "$BACKUP_DIR/docker-ps-before.txt"

check_docker() {
  local now
  now=$(docker ps -q | wc -l)
  if (( now < DOCKER_BEFORE )); then
    docker ps --format '{{.Names}}' | sort | comm -23 "$BACKUP_DIR/docker-ps-before.txt" - >&2
    die "Docker 컨테이너가 ${DOCKER_BEFORE}개 → ${now}개로 줄었습니다 (위 목록). 원래 설정 복원: cp $BACKUP_DIR/config.toml /etc/containerd/config.toml && systemctl restart containerd"
  fi
  log "Docker 컨테이너 ${now}개 정상 ($1)"
}

# ── 1. swap 끄기 ───────────────────────────────────────────────────────────
log "1/8 swap 끄기"
cp -a /etc/fstab "$BACKUP_DIR/fstab"
swapoff -a
sed -i -E 's|^([^#].*[[:space:]]swap[[:space:]].*)$|# k8s: \1|' /etc/fstab

# ── 2. 커널 모듈 · sysctl ────────────────────────────────────────────────────
log "2/8 커널 모듈과 sysctl 설정"
printf 'overlay\nbr_netfilter\n' > /etc/modules-load.d/k8s.conf
modprobe overlay
modprobe br_netfilter
cat > /etc/sysctl.d/99-k8s.conf <<'EOF'
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
EOF
sysctl --system >/dev/null

# ── 3. containerd 에 CRI 켜기 ────────────────────────────────────────────────
log "3/8 containerd CRI 활성화 + SystemdCgroup"
cp -a /etc/containerd/config.toml "$BACKUP_DIR/config.toml"
containerd config default > /tmp/containerd-config.toml
grep -q 'SystemdCgroup = false' /tmp/containerd-config.toml \
  || die "containerd 기본 설정에서 SystemdCgroup 항목을 찾지 못했습니다. 설정을 바꾸지 않았습니다."
sed -i 's/SystemdCgroup = false/SystemdCgroup = true/' /tmp/containerd-config.toml
install -m 644 /tmp/containerd-config.toml /etc/containerd/config.toml
systemctl restart containerd
sleep 5
systemctl is-active --quiet containerd || die "containerd 가 시작되지 않았습니다."
check_docker "containerd 재시작 후"

# ── 4. kubeadm · kubelet · kubectl ───────────────────────────────────────────
log "4/8 kubeadm/kubelet/kubectl ${K8S_MINOR} 설치"
apt-get update -qq
apt-get install -y -qq apt-transport-https ca-certificates curl gpg >/dev/null
install -d -m 755 /etc/apt/keyrings
curl -fsSL "https://pkgs.k8s.io/core:/stable:/${K8S_MINOR}/deb/Release.key" \
  | gpg --dearmor --yes -o /etc/apt/keyrings/kubernetes-apt-keyring.gpg
echo "deb [signed-by=/etc/apt/keyrings/kubernetes-apt-keyring.gpg] https://pkgs.k8s.io/core:/stable:/${K8S_MINOR}/deb/ /" \
  > /etc/apt/sources.list.d/kubernetes.list
apt-get update -qq
apt-get install -y -qq kubelet kubeadm kubectl >/dev/null
apt-mark hold kubelet kubeadm kubectl >/dev/null
systemctl enable --now kubelet

# ── 5. kubeadm init ─────────────────────────────────────────────────────────
log "5/8 kubeadm init (NodePort 범위 3000-32767)"
kubeadm init --config "$SCRIPT_DIR/kubeadm-config.yaml" --upload-certs
check_docker "kubeadm init 후"

install -d -o "$TARGET_USER" -g "$(id -g "$TARGET_USER")" -m 700 "$TARGET_HOME/.kube"
install -o "$TARGET_USER" -g "$(id -g "$TARGET_USER")" -m 600 /etc/kubernetes/admin.conf "$TARGET_HOME/.kube/config"
export KUBECONFIG=/etc/kubernetes/admin.conf
# 단일 노드: control-plane 노드에도 일반 Pod 를 배치한다.
kubectl taint nodes --all node-role.kubernetes.io/control-plane- || true

# ── 6. Calico ────────────────────────────────────────────────────────────────
log "6/8 Calico ${CALICO_VER} 설치"
# v3.33 부터 CRD 가 operator-crds.yaml 로 분리되었다. CRD 를 먼저 만든다.
kubectl create -f "https://raw.githubusercontent.com/projectcalico/calico/${CALICO_VER}/manifests/operator-crds.yaml"
kubectl create -f "https://raw.githubusercontent.com/projectcalico/calico/${CALICO_VER}/manifests/tigera-operator.yaml"
kubectl wait --for=condition=Established crd/installations.operator.tigera.io --timeout=120s
kubectl apply -f "$SCRIPT_DIR/calico-installation.yaml"

# ── 7. local-path-provisioner ───────────────────────────────────────────────
log "7/8 local-path-provisioner ${LOCAL_PATH_VER} 설치 (기본 StorageClass)"
kubectl apply -f "https://raw.githubusercontent.com/rancher/local-path-provisioner/${LOCAL_PATH_VER}/deploy/local-path-storage.yaml"
kubectl patch storageclass local-path -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'

# ── 8. 확인 ──────────────────────────────────────────────────────────────────
log "8/8 노드 Ready 대기"
kubectl wait --for=condition=Ready node --all --timeout=300s
kubectl get nodes -o wide
kubectl get pods -A
check_docker "설치 완료"
log "완료. 일반 사용자로 'kubectl get nodes' 를 실행해 보세요. 백업: $BACKUP_DIR"
