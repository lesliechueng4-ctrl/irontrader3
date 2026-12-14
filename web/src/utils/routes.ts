// 单票研报的地址：?code=600519&sname=贵州茅台
// 名称用 sname 而不是 name：name 已被日内抽屉（?stock=&name=）占用，两者可同时出现在地址栏。
export function researchSearch(code: string, name?: string) {
  const q = new URLSearchParams({ code });
  if (name) q.set('sname', name);
  return `?${q.toString()}`;
}

// 从其它页签点进作战大屏时，去掉研报参数 code、sname。stock、name 留给日内抽屉。
// 没有 code 时原样返回，避免把中文重新编码。直接打开 /?code= 仍由 researchEntryTarget 跳去研报。
export function dashboardEntrySearch(search: string): string {
  const raw = search.startsWith('?') ? search.slice(1) : search;
  if (!raw) return search;
  const parts = raw.split('&');
  const keyOf = (part: string) => {
    const eq = part.indexOf('=');
    const key = eq === -1 ? part : part.slice(0, eq);
    try {
      return decodeURIComponent(key.replace(/\+/g, ' '));
    } catch {
      return key;
    }
  };
  if (!parts.some((part) => keyOf(part) === 'code')) return search;
  const kept = parts.filter((part) => {
    if (!part) return false;
    const key = keyOf(part);
    return key !== 'code' && key !== 'sname';
  });
  return kept.length ? `?${kept.join('&')}` : '';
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
