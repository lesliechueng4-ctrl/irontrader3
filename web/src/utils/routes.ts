// 单票研报的地址：?code=600519&sname=贵州茅台
// 名称用 sname 而不是 name：name 已被日内抽屉（?stock=&name=）占用，两者可同时出现在地址栏。
export function researchSearch(code: string, name?: string) {
  const q = new URLSearchParams({ code });
  if (name) q.set('sname', name);
  return `?${q.toString()}`;
}

// 根路径带着 6 位 code 时直接进单票研报，并原样保留 query（含 sname、stock、name）。
// 只有 code 是 6 位数字才跳；?stock= / ?name= 单独出现时仍留在作战大屏。
export function researchEntryTarget(pathname: string, search: string): string | null {
  if (pathname !== '/') return null;
  const q = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
  if (!/^\d{6}$/.test(q.get('code') ?? '')) return null;
  const suffix = search ? (search.startsWith('?') ? search : `?${search}`) : '';
  return `/research${suffix}`;
}
