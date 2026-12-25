// 70% wallet history (first page and up to two follow-ups), 30% transfers. 50 VUs for 60 s.
// Needs loadtest/seed_volume.py. The thresholds only make k6 report each route on its own.
import http from 'k6/http';
import { check, fail } from 'k6';

const BASE = __ENV.BASE_URL || 'http://api:8080';
const USERS = 50;
const PASSWORD = 'payflow-demo-password'; // public demo password, local use only

export const options = {
  vus: 50,
  duration: '60s',
  setupTimeout: '180s',
  summaryTrendStats: ['avg', 'min', 'med', 'p(95)', 'p(99)', 'max', 'count'],
  thresholds: {
    'http_req_duration{route:listing}': ['max>=0'],
    'http_req_duration{route:transfer}': ['max>=0'],
    'http_reqs{route:listing}': ['count>=0'],
    'http_reqs{route:transfer}': ['count>=0'],
    checks: ['rate>=0'],
  },
};

const walletId = (n) => `10ad0000-0000-4000-8000-${String(n).padStart(12, '0')}`;

function headers(token, extra) {
  return Object.assign(
    { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    extra,
  );
}

function login(email) {
  const res = http.post(`${BASE}/v1/auth/login`, JSON.stringify({ email, password: PASSWORD }), {
    headers: { 'Content-Type': 'application/json' },
  });
  if (res.status !== 200) fail(`login of ${email} failed with ${res.status}`);
  return res.json('access_token');
}

function setCustomerLimit(adminToken, limit) {
  const res = http.put(
    `${BASE}/v1/admin/rate-limits/customer`,
    JSON.stringify({ limit, window_s: 60 }),
    { headers: headers(adminToken) },
  );
  if (res.status !== 200) fail(`setting the rate limit failed with ${res.status}`);
}

export function setup() {
  const admin = login('admin@payflow.dev');
  setCustomerLimit(admin, 1000000);
  const users = [];
  for (let n = 1; n <= USERS; n++) {
    users.push({ token: login(`load${n}@payflow.dev`), wallet: walletId(n) });
  }
  return { admin, users };
}

export function teardown(data) {
  setCustomerLimit(data.admin, 60);
}

function history(user) {
  const url = `${BASE}/v1/wallets/${user.wallet}/transactions?limit=50`;
  let cursor = null;
  for (let page = 0; page < 3; page++) {
    const res = http.get(cursor ? `${url}&cursor=${cursor}` : url, {
      headers: headers(user.token),
      tags: { route: 'listing', name: 'wallet_history' },
    });
    if (!check(res, { 'history is 200': (r) => r.status === 200 })) return;
    cursor = res.json('next_cursor');
    if (!cursor) return;
  }
}

function transfer(user, self) {
  const other = (self + 1 + Math.floor(Math.random() * (USERS - 1))) % USERS;
  const res = http.post(
    `${BASE}/v1/transactions/transfer`,
    JSON.stringify({
      from_wallet_id: user.wallet,
      to_wallet_id: walletId(other + 1),
      amount_minor: 1,
      currency: 'INR',
    }),
    {
      headers: headers(user.token, {
        'Idempotency-Key': `load-${__VU}-${__ITER}-${Date.now()}`,
      }),
      tags: { route: 'transfer', name: 'transfer' },
    },
  );
  check(res, { 'transfer is 201': (r) => r.status === 201 });
}

export default function (data) {
  const self = (__VU - 1) % USERS;
  const user = data.users[self];
  if (Math.random() < 0.7) history(user);
  else transfer(user, self);
}
