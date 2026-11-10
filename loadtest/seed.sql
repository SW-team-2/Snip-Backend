-- 부하테스트용 데이터를 매번 같은 상태로 다시 채운다.
-- 'loadtest' 사용자의 링크·클릭만 지우고 다시 만들며, 다른 사용자의 데이터는 건드리지 않는다.
--
-- 사용법 (팀 서버의 개발 DB 컨테이너에서 실행):
--   docker exec -i snip-dev-db psql -U snip -d snip \
--     -v links=10000 -v clicks=500000 -v skew=3 < seed.sql
--
--   links : 미리 만들 단축 링크 수. 코드는 lt000001 ~ lt0NNNNN (k6 스크립트와 같은 규칙)
--   clicks: 미리 쌓아 둘 클릭 수. 샤딩 효과를 보려면 수백만 건 이상 권장
--   skew  : 인기 링크 쏠림 정도. 클수록 앞번호 링크에 클릭이 몰린다 (k6 의 SKEW 와 같은 값 사용)

\set ON_ERROR_STOP on
\timing on

BEGIN;

INSERT INTO users (username, created_at)
VALUES ('loadtest', now() AT TIME ZONE 'utc')
ON CONFLICT (username) DO NOTHING;

-- 이전 테스트 데이터 정리 (클릭 → 링크 순서. 외래키 때문)
DELETE FROM clicks
WHERE url_id IN (SELECT id FROM urls WHERE user_id = (SELECT id FROM users WHERE username = 'loadtest'));
DELETE FROM urls
WHERE user_id = (SELECT id FROM users WHERE username = 'loadtest');

-- 링크: lt000001 형식 (8자, 코드 컬럼 길이 10 이내)
INSERT INTO urls (user_id, code, original_url, created_at)
SELECT (SELECT id FROM users WHERE username = 'loadtest'),
       'lt' || lpad(n::text, 6, '0'),
       'https://example.com/seed/' || n,
       (now() AT TIME ZONE 'utc') - random() * interval '30 days'
FROM generate_series(1, :links) AS n;

-- 클릭: 최근 30일에 흩뿌리고, 인기 링크에 몰리도록 random()^skew 로 링크 번호를 고른다.
-- MATERIALIZED: 링크 번호를 행마다 한 번만 뽑도록 고정 (조인 중에 random() 이 다시 계산되는 것을 막음)
WITH picks AS MATERIALIZED (
    SELECT g,
           greatest(1, ceil(:links * power(random(), :skew)))::int AS idx,
           random() AS r1, random() AS r2, random() AS r3, random() AS r4
    FROM generate_series(1, :clicks) AS g
)
INSERT INTO clicks (url_id, clicked_at, referrer, device, browser, visitor_hash)
SELECT u.id,
       (now() AT TIME ZONE 'utc') - p.r1 * interval '30 days',
       (ARRAY['google.com', 'instagram.com', 'kakao.com', NULL])[1 + floor(p.r2 * 4)::int],
       (ARRAY['mobile', 'mobile', 'desktop', 'tablet'])[1 + floor(p.r3 * 4)::int],
       (ARRAY['Chrome', 'Safari', 'Samsung Internet', 'Edge', 'Firefox'])[1 + floor(p.r4 * 5)::int],
       encode(sha256(convert_to('visitor-' || floor(p.r4 * 50000)::text, 'UTF8')), 'hex')
FROM picks AS p
JOIN urls AS u ON u.code = 'lt' || lpad(p.idx::text, 6, '0');

COMMIT;

-- 대량으로 넣은 뒤 통계 정보를 갱신해야 쿼리 계획이 실제 데이터 양에 맞춰진다.
ANALYZE users;
ANALYZE urls;
ANALYZE clicks;

SELECT (SELECT count(*) FROM urls  WHERE user_id = (SELECT id FROM users WHERE username = 'loadtest')) AS loadtest_links,
       (SELECT count(*) FROM clicks c JOIN urls u ON u.id = c.url_id
         WHERE u.user_id = (SELECT id FROM users WHERE username = 'loadtest')) AS loadtest_clicks;
