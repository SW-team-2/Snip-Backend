// Snip 백엔드 부하테스트 (k6)
//
// 실제 사용 비율을 흉내 낸 요청 묶음(MIX)을 smoke / load / stress / soak 강도(TEST_TYPE)로 돌린다.
// 아키텍처 확장(로드밸런서·캐시·DB 복제) 전후에 같은 스크립트·같은 데이터로 돌려서 비교한다.
//
// 환경변수 (k6 run -e 이름=값)
//   BASE_URL  대상 백엔드 주소                       (기본 http://localhost:5003)
//   TEST_TYPE smoke | load | stress | soak           (기본 smoke)
//   MIX       mixed | read | write                   (기본 mixed)
//   RATE      load·soak 테스트의 초당 요청 수         (기본 50)
//   SOAK_DURATION soak 테스트 시간                   (기본 30m)
//   MAX_RATE  stress 테스트에서 올라갈 최대 초당 요청 수 (기본 1000)
//   LINKS     seed.sql 로 만든 링크 수               (기본 10000, seed 와 같은 값)
//   SKEW      인기 링크 쏠림 정도                     (기본 3, seed 와 같은 값)

import http from 'k6/http';
import { check, fail } from 'k6';

const BASE_URL = (__ENV.BASE_URL || 'http://localhost:5003').replace(/\/$/, '');
const TEST_TYPE = __ENV.TEST_TYPE || 'smoke';
const MIX_NAME = __ENV.MIX || 'mixed';
const SOAK_DURATION = __ENV.SOAK_DURATION || '30m';
const RATE = parseInt(__ENV.RATE || '50', 10);
const MAX_RATE = parseInt(__ENV.MAX_RATE || '1000', 10);
const LINKS = parseInt(__ENV.LINKS || '10000', 10);
const SKEW = parseFloat(__ENV.SKEW || '3');

// 요청 비율
//   mixed: 실제 사용 패턴. 단축 URL 서비스는 리다이렉트(읽기)가 압도적으로 많다.
//   read : 조회만. 캐시 효과를 따로 볼 때 사용
//   write: 링크 생성만. 쓰기 처리량을 따로 볼 때 사용 (캐시·DB 복제는 쓰기를 줄여 주지 않음)
// 주의: 리다이렉트는 조회와 함께 클릭 1건을 저장(쓰기)한다. read 에서도 clicks 쓰기는 발생한다.
const MIXES = {
  mixed: [
    ['redirect', 0.90],   // GET /{code}
    ['analytics', 0.05],  // GET /api/links/{id}/analytics (가장 무거운 집계)
    ['create', 0.04],     // POST /api/links
    ['list', 0.01],       // GET /api/links
  ],
  read: [
    ['redirect', 0.94],
    ['analytics', 0.05],
    ['list', 0.01],
  ],
  write: [
    ['create', 1.0],
  ],
};
if (!MIXES[MIX_NAME]) {
  throw new Error(`MIX 는 mixed / read / write 중 하나여야 합니다: ${MIX_NAME}`);
}
const MIX = MIXES[MIX_NAME];
// stress 에서 한계 판단에 쓰는 대표 요청 (요청 묶음에서 가장 비중이 큰 것)
const PRIMARY = MIX[0][0];

// 초당 요청 수를 고정하는 방식(arrival-rate). 서버가 느려져도 요청이 일정하게 들어와 전후 비교가 공정하다.
const SCENARIOS = {
  smoke: {
    executor: 'constant-arrival-rate',
    rate: 2, timeUnit: '1s', duration: '1m',
    preAllocatedVUs: 2, maxVUs: 10,
  },
  load: {
    executor: 'constant-arrival-rate',
    rate: RATE, timeUnit: '1s', duration: '10m',
    preAllocatedVUs: 50, maxVUs: 500,
  },
  stress: {
    // 10 → MAX_RATE 까지 계단식으로 올린다. 기준(thresholds)을 넘으면 그 시점에서 중단 → 그때의 RPS 가 한계.
    executor: 'ramping-arrival-rate',
    startRate: 10, timeUnit: '1s',
    preAllocatedVUs: 100, maxVUs: 2000,
    stages: [
      { target: Math.round(MAX_RATE * 0.1), duration: '1m' },
      { target: Math.round(MAX_RATE * 0.25), duration: '2m' },
      { target: Math.round(MAX_RATE * 0.5), duration: '2m' },
      { target: Math.round(MAX_RATE * 0.75), duration: '2m' },
      { target: MAX_RATE, duration: '2m' },
      { target: MAX_RATE, duration: '1m' },
    ],
  },
  soak: {
    // 같은 부하를 오래 유지: 메모리 누수, DB 연결 고갈, 시간에 따른 응답 시간 변화를 확인
    executor: 'constant-arrival-rate',
    rate: RATE, timeUnit: '1s', duration: SOAK_DURATION,
    preAllocatedVUs: 50, maxVUs: 500,
  },
};

if (!SCENARIOS[TEST_TYPE]) {
  throw new Error(`TEST_TYPE 은 smoke / load / stress / soak 중 하나여야 합니다: ${TEST_TYPE}`);
}

// 합격 기준. stress 에서는 에러율과 대표 요청(PRIMARY)의 p95 가 기준을 넘는 순간 멈춰 한계 지점을 기록한다.
const stop = TEST_TYPE === 'stress';
function limit(expr) {
  return stop ? [{ threshold: expr, abortOnFail: true, delayAbortEval: '30s' }] : [expr];
}

// 요청별 p95 기준 (ms)
const P95 = { redirect: 300, analytics: 1000, create: 500, list: 500 };

export const options = {
  scenarios: { [TEST_TYPE]: SCENARIOS[TEST_TYPE] },
  thresholds: Object.assign(
    { http_req_failed: limit('rate<0.01') },
    ...MIX.map(([name]) => ({
      [`http_req_duration{name:${name}}`]:
        name === PRIMARY ? limit(`p(95)<${P95[name]}`) : [`p(95)<${P95[name]}`],
    })),
  ),
  // 리포트에 p99 도 표시
  summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  // 리다이렉트를 따라가지 않는다. 따라가면 원본 사이트(외부)까지 요청을 보내 측정이 오염된다.
  maxRedirects: 0,
};

// 리다이렉트 응답(302)은 정상이므로 실패로 세지 않게 한다.
http.setResponseCallback(http.expectedStatuses(200, 201, 302));

function headers(userId) {
  return { 'Content-Type': 'application/json', 'X-User-Id': String(userId) };
}

// 테스트 시작 전 1회: seed.sql 로 만든 'loadtest' 사용자와 그 링크 id 를 가져온다.
export function setup() {
  const res = http.post(`${BASE_URL}/api/users`, JSON.stringify({ name: 'loadtest' }), {
    headers: { 'Content-Type': 'application/json' },
  });
  if (res.status === 201) {
    fail("'loadtest' 사용자가 없어 새로 만들어졌습니다. 먼저 seed.sql 로 데이터를 채우세요.");
  }
  if (res.status !== 200) {
    fail(`사용자 조회 실패 (${res.status}): ${res.body}`);
  }
  const userId = res.json('data.id');

  // 통계 조회 대상: 클릭이 많은 상위 링크 (사용자는 주로 인기 링크의 통계를 본다)
  const list = http.get(`${BASE_URL}/api/links?page=1&pageSize=100&sort=clicksDesc`, {
    headers: headers(userId),
  });
  if (list.status !== 200) {
    fail(`링크 목록 조회 실패 (${list.status}): ${list.body}`);
  }
  const linkIds = list.json('data.items').map((item) => item.id);
  if (linkIds.length === 0) {
    fail('loadtest 사용자의 링크가 없습니다. 먼저 seed.sql 을 실행하세요.');
  }
  return { userId, linkIds };
}

// 인기 링크에 몰리는 분포로 코드 선택 (seed.sql 과 같은 규칙: random()^SKEW)
function pickCode() {
  const idx = Math.max(1, Math.ceil(LINKS * Math.pow(Math.random(), SKEW)));
  return 'lt' + String(idx).padStart(6, '0');
}

function pickAction() {
  let r = Math.random();
  for (const [name, weight] of MIX) {
    if (r < weight) return name;
    r -= weight;
  }
  return MIX[0][0];
}

export default function (data) {
  const action = pickAction();

  if (action === 'redirect') {
    const res = http.get(`${BASE_URL}/${pickCode()}`, { tags: { name: 'redirect' } });
    check(res, { 'redirect 302': (r) => r.status === 302 });
  } else if (action === 'analytics') {
    const id = data.linkIds[Math.floor(Math.random() * data.linkIds.length)];
    const res = http.get(`${BASE_URL}/api/links/${id}/analytics?visitTimeGranularity=day`, {
      headers: headers(data.userId),
      tags: { name: 'analytics' },
    });
    check(res, { 'analytics 200': (r) => r.status === 200 });
  } else if (action === 'create') {
    const body = JSON.stringify({ originalUrl: `https://example.com/k6/${__VU}-${__ITER}-${Date.now()}` });
    const res = http.post(`${BASE_URL}/api/links`, body, {
      headers: headers(data.userId),
      tags: { name: 'create' },
    });
    check(res, { 'create 201': (r) => r.status === 201 });
  } else {
    const res = http.get(`${BASE_URL}/api/links?page=1&pageSize=20`, {
      headers: headers(data.userId),
      tags: { name: 'list' },
    });
    check(res, { 'list 200': (r) => r.status === 200 });
  }
}
