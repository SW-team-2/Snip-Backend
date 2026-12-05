#!/usr/bin/env bash
# Alloy 트레이스 수신(4318)을 쿠버네티스 노드에만 연다. 팀 서버(sogang004)에서 실행한다 (sudo 를 묻는다).
#
#   bash ~/snip-monitoring/otlp-firewall.sh            # 규칙 넣기 (다시 실행해도 같은 규칙 하나만 남는다)
#   bash ~/snip-monitoring/otlp-firewall.sh status     # 지금 규칙 보기
#   bash ~/snip-monitoring/otlp-firewall.sh remove     # 규칙 지우기
#
# 왜 필요한가
#   워커 노드(sogang011 · 013 · 014 · 015)의 API Pod 는 sogang004 의 Docker 브리지 주소(172.17.0.1)에 닿지 않는다.
#   그래서 .env 의 OTLP_NODE_ADDR 로 4318 을 노드 IP(163.239.77.77)에도 연다 (docker-compose.yml 의 alloy).
#   Docker 가 연 포트는 ufw 규칙을 거치지 않으므로, 그대로 두면 학교망 전체에서 닿는다.
#   Docker 가 매번 먼저 확인하는 DOCKER-USER 체인에서 eth0 으로 들어오는 4318 요청을 노드 IP 만 통과시킨다.
#   (같은 서버의 Pod 는 eth0 을 거치지 않으므로 이 규칙과 관계없다)
#
# 재부팅하면 규칙이 사라진다. 서버를 다시 켠 뒤에는 이 스크립트를 다시 실행한다 (status 로 확인).
# 노드를 더하거나 빼면 다시 실행한다 (노드 IP 는 kubectl get nodes 에서 읽는다).
set -euo pipefail

IFACE=${IFACE:-eth0}
PORT=4318
TAG=snip-otlp
log() { printf '\033[1;34m[otlp-firewall]\033[0m %s\n' "$*"; }

remove_rules() {
  # 이 스크립트가 넣은 규칙(주석 snip-otlp)만 지운다
  { sudo iptables -S DOCKER-USER | grep -- "--comment $TAG" || true; } | sed 's/^-A /-D /' | while read -r rule; do
    # shellcheck disable=SC2086
    sudo iptables $rule
  done
}

case ${1:-apply} in
  status)
    sudo iptables -S DOCKER-USER | grep -- "--comment $TAG" || echo "규칙 없음 (4318 이 노드 IP 에 열려 있다면 학교망에서 닿습니다)"
    exit 0 ;;
  remove)
    remove_rules
    log "지웠습니다. .env 의 OTLP_NODE_ADDR 도 지우고 'docker compose up -d alloy' 로 포트를 닫으세요."
    exit 0 ;;
  apply) ;;
  *) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

NODES=()
while read -r ip; do
  [[ -n $ip ]] && NODES+=("$ip")
done < <(kubectl get nodes -o jsonpath='{range .items[*]}{.status.addresses[?(@.type=="InternalIP")].address}{"\n"}{end}')
(( ${#NODES[@]} > 0 )) || { echo "노드 IP 를 읽지 못했습니다 (kubectl get nodes)." >&2; exit 1; }
log "허용할 노드: ${NODES[*]}"

sudo iptables -L DOCKER-USER -n >/dev/null 2>&1 || { echo "DOCKER-USER 체인이 없습니다 (Docker 가 돌고 있나요?)." >&2; exit 1; }
remove_rules

# 맨 위에 차례로 끼워 넣으므로 막는 규칙을 먼저 넣고, 허용 규칙을 그 위에 넣는다.
# --ctorigdstport: Docker 가 주소를 바꾸기(DNAT) 전의 목적지 포트
match=(-i "$IFACE" -p tcp -m conntrack --ctorigdstport "$PORT" -m comment --comment "$TAG")
sudo iptables -I DOCKER-USER 1 "${match[@]}" -j DROP
for ip in "${NODES[@]}"; do
  sudo iptables -I DOCKER-USER 1 -s "$ip" "${match[@]}" -j RETURN
done

log "적용했습니다:"
sudo iptables -S DOCKER-USER | grep -- "--comment $TAG"
