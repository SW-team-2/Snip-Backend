"""롤백 출력 비밀값 가리기 (#30)."""

import pytest

from snip_ops_mcp.redact import MASK, redact, secrets_from_env_file


def test_reads_only_secret_like_keys_from_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# 주석\n"
        "POSTGRES_USER=snip\n"
        "POSTGRES_PASSWORD='SuperSecret123'\n"
        "export JWT_SECRET=jwt-secret-value\n"
        'DATABASE_URL="postgresql://snip:SuperSecret123@db:5432/snip"\n'
        "APP_IMAGE=hjkim18/snip-backend:prod-57\n"
        "EMPTY_TOKEN=\n",
        encoding="utf-8",
    )
    assert secrets_from_env_file(env) == [
        "SuperSecret123",
        "jwt-secret-value",
        "postgresql://snip:SuperSecret123@db:5432/snip",
    ]


def test_missing_env_file_gives_nothing(tmp_path):
    assert secrets_from_env_file(tmp_path / "nope") == []


def test_known_values_are_masked_even_without_pattern():
    out = redact("connect failed (pw SuperSecret123) user snip", ["SuperSecret123", "snip"])
    assert "SuperSecret123" not in out
    assert "user snip" in out  # 짧은 값은 값 일치로 가리지 않는다


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        ("sqlalchemy: postgresql+psycopg://snip:p4ssw0rd!@snip-db/snip", "p4ssw0rd!"),
        ("POSTGRES_PASSWORD=hunter2hunter2", "hunter2hunter2"),
        ("JWT_SECRET_KEY: 'jwt-value-1234'", "jwt-value-1234"),
        ('{"api_key": "abc123def456"}', "abc123def456"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
        ("key sk-ant-api03-AbCdEfGhIjKlMnOp_qrs", "AbCdEfGhIjKlMnOp"),
        (
            "token MTIzNDU2Nzg5MDEyMzQ1Njc4OTA.GabcDE.abcdefghijklmnopqrstuvwxyz0123456789",
            "abcdefghijklmnopqrstuvwxyz0123456789",
        ),
    ],
)
def test_common_secret_formats_are_masked(text, leak):
    out = redact(text)
    assert leak not in out
    assert MASK in out


def test_normal_deploy_output_is_untouched():
    text = (
        "[deployctl] 롤백 계획: prod-57 → prod-56 (alembic 3d954ef3e0ca, 요청자 홍길동)\n"
        " Container snip-api  Recreated\n"
        '{"ts":"2026-11-14T01:00:00Z","level":"error","msg":"KeyError: \'code\'","path":"/abc"}'
    )
    assert redact(text, ["SuperSecret123"]) == text


def test_longer_secret_is_masked_before_its_prefix():
    out = redact("url=postgresql://u:SuperSecret123@db", ["SuperSecret123", "postgresql://u:SuperSecret123@db"])
    assert "SuperSecret123" not in out
