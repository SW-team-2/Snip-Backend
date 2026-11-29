#!/usr/bin/env bash
# kubeadm 클러스터 제거 + 시스템 설정 원복 (install-kubeadm.sh 의 역순)
#
#   sudo bash ~/Snip-Backend/ops/k8s/cluster/uninstall-kubeadm.sh /root/k8s-install-backup-YYYYmmdd-HHMMSS
#
# Docker 컨테이너와 이미지는 건드리지 않는다 (k8s 는 containerd 의 k8s.io namespace 만 쓴다).
set -euo pipefail
BACKUP_DIR=${1:?사용법: sudo bash $0 <install-kubeadm.sh 가 만든 백업 폴더>}
[[ $EUID -eq 0 ]] || { echo "sudo 로 실행하세요" >&2; exit 1; }
[[ -f $BACKUP_DIR/config.toml && -f $BACKUP_DIR/fstab ]] || { echo "백업 파일이 없습니다: $BACKUP_DIR" >&2; exit 1; }

DOCKER_BEFORE=$(docker ps -q | wc -l)

kubeadm reset -f || true
apt-mark unhold kubelet kubeadm kubectl || true
apt-get purge -y -qq kubelet kubeadm kubectl || true
rm -f /etc/apt/sources.list.d/kubernetes.list /etc/apt/keyrings/kubernetes-apt-keyring.gpg
rm -rf /etc/cni/net.d /var/lib/calico /etc/kubernetes /var/lib/kubelet /var/lib/etcd
# Calico 가 만든 iptables 체인만 지운다 (Docker 규칙은 유지)
for t in filter nat mangle raw; do
  iptables -t "$t" -S 2>/dev/null | grep -E '^-A .*cali-|^-A (KUBE|cali)' | sed 's/^-A/-D/' \
    | while read -r rule; do iptables -t "$t" $rule 2>/dev/null || true; done
done
ip link delete vxlan.calico 2>/dev/null || true

install -m 644 "$BACKUP_DIR/config.toml" /etc/containerd/config.toml
systemctl restart containerd
cp -a "$BACKUP_DIR/fstab" /etc/fstab
swapon -a
rm -f /etc/modules-load.d/k8s.conf /etc/sysctl.d/99-k8s.conf

sleep 5
echo "Docker 컨테이너: 제거 전 ${DOCKER_BEFORE}개 → 지금 $(docker ps -q | wc -l)개"
