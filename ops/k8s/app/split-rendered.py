#!/usr/bin/env python3
"""scale-out.sh 가 쓰는 도우미: 'kubectl kustomize' 결과를 적용 순서대로 두 파일로 나눈다.

    python3 split-rendered.py <rendered.yaml> <first.yaml> <rest.yaml> [--skip-db]

first.yaml  Namespace 와 NginxProxy. NginxProxy 는 Gateway 보다 먼저 있어야 한다.
            Gateway 가 먼저 생기면 NGINX Gateway Fabric 이 NginxProxy 없이 기본값
            (nginx 1개, 아무 노드, Service LoadBalancer)으로 nginx 를 만들고, 뒤에 생긴
            NginxProxy 는 컨트롤러를 다시 시작할 때까지 반영하지 않는다 (2026-12-05 dev 에서 겪음).
            nginx 가 입구 노드(sogang004)에 없으면 externalTrafficPolicy: Local 때문에
            외부 요청이 끊긴다.
rest.yaml   나머지 전부.

--skip-db   DB 복제로 옮기기 전(Service db 가 아직 단일 PostgreSQL 을 가리킬 때)에 쓴다.
            - DB 리소스(라벨 snip.io/part=db-cluster · db-service)를 뺀다.
              'kubectl apply -l' 로 거르면 kubectl 이 거르기 전에 모든 종류를 확인하므로
              CloudNativePG 가 설치돼 있지 않을 때 실패한다.
            - API 의 DATABASE_READ_HOST(snip-pg-ro)를 뺀다. replica 가 없으므로
              통계도 primary 에서 읽는다.

YAML 해석 없이 줄 단위로 처리한다
(kustomize 출력 형식이 일정하고, 서버에 PyYAML 이 없을 수 있다).
"""

import re
import sys

DB_LABEL = re.compile(r"^\s+snip\.io/part: (db-cluster|db-service)\s*$", re.M)
FIRST_KIND = re.compile(r"^kind: (Namespace|NginxProxy)\s*$", re.M)
PROXY_KIND = re.compile(r"^kind: NginxProxy\s*$", re.M)
READ_HOST = "DATABASE_READ_HOST"


def documents(text: str) -> list[str]:
    docs, cur = [], []
    for line in text.splitlines(keepends=True):
        if line.rstrip("\n") == "---":
            docs.append("".join(cur))
            cur = []
        else:
            cur.append(line)
    docs.append("".join(cur))
    return [d for d in docs if d.strip()]


def drop_env(doc: str, name: str) -> str:
    """'- name: <name>' 로 시작하는 env 항목 하나(그 아래 더 깊게 들여 쓴 줄 포함)를 지운다."""
    out, skip_deeper_than = [], None
    for line in doc.splitlines(keepends=True):
        indent = len(line) - len(line.lstrip(" "))
        if skip_deeper_than is not None:
            if line.strip() and indent > skip_deeper_than:
                continue
            skip_deeper_than = None
        if line.strip() == f"- name: {name}":
            skip_deeper_than = indent
            continue
        out.append(line)
    return "".join(out)


def split(text: str, skip_db: bool) -> tuple[list[str], list[str]]:
    first, rest = [], []
    for doc in documents(text):
        if skip_db:
            if DB_LABEL.search(doc):
                continue
            doc = drop_env(doc, READ_HOST)
        (first if FIRST_KIND.search(doc) else rest).append(doc)
    return first, rest


def write(path: str, docs: list[str]) -> None:
    with open(path, "w") as f:
        f.write("---\n".join(docs))


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 3:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    rendered, first_path, rest_path = args
    with open(rendered) as f:
        first, rest = split(f.read(), skip_db="--skip-db" in argv)
    if not any(PROXY_KIND.search(d) for d in first):
        print("NginxProxy 가 없습니다 (overlays 렌더링 결과를 확인하세요).", file=sys.stderr)
        return 1
    write(first_path, first)
    write(rest_path, rest)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
