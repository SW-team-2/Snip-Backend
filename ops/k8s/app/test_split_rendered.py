"""split-rendered.py 테스트.

ops/ 는 CI 이미지에 들어가지 않으므로 직접 실행한다: python -m pytest ops/k8s/app/
"""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "split_rendered", Path(__file__).resolve().parent / "split-rendered.py"
)
sr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sr)

RENDERED = """apiVersion: v1
kind: Namespace
metadata:
  name: snip-dev
---
apiVersion: v1
kind: Service
metadata:
  labels:
    snip.io/part: db-service
  name: db
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: snip-api
spec:
  template:
    spec:
      containers:
      - env:
        - name: CLICK_WRITE_MODE
          value: stream
        - name: DATABASE_READ_HOST
          value: snip-pg-ro
        - name: FORWARDED_ALLOW_IPS
          value: 10.244.0.0/16
        name: snip-api
---
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: snip-gateway
---
apiVersion: gateway.nginx.org/v1alpha2
kind: NginxProxy
metadata:
  name: snip-gateway
---
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata:
  labels:
    snip.io/part: db-cluster
  name: snip-pg
"""


def kinds(docs):
    return [line for d in docs for line in d.splitlines() if line.startswith("kind: ")]


def test_namespace_and_nginxproxy_go_first():
    first, rest = sr.split(RENDERED, skip_db=False)
    assert kinds(first) == ["kind: Namespace", "kind: NginxProxy"]
    assert kinds(rest) == ["kind: Service", "kind: Deployment", "kind: Gateway", "kind: Cluster"]


def test_skip_db_drops_db_resources_and_read_host():
    _, rest = sr.split(RENDERED, skip_db=True)
    assert kinds(rest) == ["kind: Deployment", "kind: Gateway"]
    api = rest[0]
    assert "DATABASE_READ_HOST" not in api and "snip-pg-ro" not in api
    # 앞뒤 항목은 그대로
    assert "- name: CLICK_WRITE_MODE\n          value: stream\n" in api
    assert "- name: FORWARDED_ALLOW_IPS\n          value: 10.244.0.0/16\n" in api


def test_without_skip_db_read_host_is_kept():
    _, rest = sr.split(RENDERED, skip_db=False)
    assert "value: snip-pg-ro" in rest[1]
