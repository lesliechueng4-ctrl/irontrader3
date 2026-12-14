import assert from 'node:assert/strict';
import { test } from 'node:test';
import { dashboardEntrySearch, researchEntryTarget } from './routes.ts';

test('/?code=600519 goes to /research and keeps the query', () => {
  assert.equal(
    researchEntryTarget('/', '?code=600519&sname=贵州茅台'),
    '/research?code=600519&sname=贵州茅台',
  );
});

test('/?code=603232 keeps sname and does not drop intraday stock/name', () => {
  assert.equal(
    researchEntryTarget('/', '?code=603232&sname=格尔软件&stock=600519&name=贵州茅台'),
    '/research?code=603232&sname=格尔软件&stock=600519&name=贵州茅台',
  );
});

test('entering the dashboard drops code and sname but keeps stock and name', () => {
  assert.equal(
    dashboardEntrySearch('?code=603232&sname=格尔软件&stock=600519&name=贵州茅台'),
    '?stock=600519&name=贵州茅台',
  );
});

test('dashboard query is unchanged when there is no code', () => {
  assert.equal(dashboardEntrySearch('?stock=600519&name=贵州茅台'), '?stock=600519&name=贵州茅台');
  assert.equal(dashboardEntrySearch(''), '');
});

test('root without a 6-digit code stays on the dashboard', () => {
  assert.equal(researchEntryTarget('/', '?stock=600519&name=贵州茅台'), null);
  assert.equal(researchEntryTarget('/', '?code=60051'), null);
  assert.equal(researchEntryTarget('/', '?code=6005190'), null);
  assert.equal(researchEntryTarget('/', '?code=abcdef'), null);
  assert.equal(researchEntryTarget('/research', '?code=600519'), null);
  assert.equal(researchEntryTarget('/scanners', '?code=600519'), null);
});
