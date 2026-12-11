"""飞书 client_vars：页内同源 API 拉取（对齐 Node fetchClientVarsFromPage）。"""

from __future__ import annotations

FETCH_CLIENT_VARS_FROM_PAGE_JS = r'''
async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  const readChildren = (entry) => {
    const raw = entry?.children ?? entry?.data?.children;
    if (Array.isArray(raw)) return raw.map(String);
    if (raw && typeof raw === 'object') {
      const out = [];
      for (const v of Object.values(raw)) {
        if (Array.isArray(v)) out.push(...v.map(String));
      }
      return out;
    }
    return [];
  };

  const mergeBlockMap = (into, add) => {
    for (const [id, entry] of Object.entries(add || {})) {
      const prev = into[id];
      if (!prev) {
        into[id] = entry;
        continue;
      }
      const kids = [...readChildren(prev)];
      const seen = new Set(kids);
      for (const c of readChildren(entry)) {
        if (!seen.has(c)) {
          seen.add(c);
          kids.push(c);
        }
      }
      into[id] = { ...prev, ...entry, children: kids };
    }
  };

  const firstCursorOf = (nc) => {
    if (typeof nc === 'string') return nc;
    if (Array.isArray(nc)) {
      for (const v of nc) if (typeof v === 'string' && v) return v;
      return '';
    }
    if (nc && typeof nc === 'object') {
      for (const v of Object.values(nc)) {
        if (typeof v === 'string' && v) return v;
      }
    }
    return '';
  };

  // Never interpret absent or malformed page data as an explicit end.
  const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
  const pageData = (response) => {
    const data = response?.data;
    if (response?.code !== 0 || !isObject(data) ||
        !isObject(data.block_map) || typeof data.has_more !== 'boolean' ||
        (data.skip_blocks != null && !Array.isArray(data.skip_blocks))) return null;
    return data;
  };

  const getJson = async (path) => {
    const res = await fetch(path, {
      credentials: 'include',
      headers: { Accept: 'application/json' },
    });
    if (res.status === 401 || res.status === 403) {
      const err = new Error('need-login');
      err.abort = 'need-login';
      throw err;
    }
    if (!res.ok) {
      const err = new Error(`HTTP ${res.status} ${path}`);
      err.abort = 'unavailable';
      throw err;
    }
    return res.json();
  };

  const parseDoc = () => {
    const u = new URL(location.href);
    const m = u.pathname.match(/^\/(docx|docs|wiki)\/([A-Za-z0-9_-]{8,})/);
    if (!m) return null;
    return { docType: m[1], token: m[2], host: u.host };
  };

  const findSpaceId = (info, wikiToken) => {
    const data = info?.data ?? {};
    const nodes = data.nodes ?? data;
    if (nodes && typeof nodes === 'object') {
      const self = nodes[wikiToken];
      if (self?.space_id != null) return String(self.space_id);
      for (const v of Object.values(nodes)) {
        if (v?.space_id != null) return String(v.space_id);
      }
    }
    if (data.space_id != null) return String(data.space_id);
    return undefined;
  };

  const resolveObj = async (doc) => {
    if (doc.docType !== 'wiki') {
      return { objToken: doc.token, title: undefined };
    }
    const info = await getJson(`/space/api/wiki/v2/tree/get_info/?wiki_token=${doc.token}`);
    const spaceId = findSpaceId(info, doc.token);
    const nodeQuery = spaceId
      ? `?wiki_token=${doc.token}&space_id=${spaceId}`
      : `?wiki_token=${doc.token}`;
    const node = await getJson(`/space/api/wiki/v2/tree/get_node/${nodeQuery}`);
    const n = node?.data?.node ?? node?.data ?? {};
    return {
      objToken: String(n.obj_token ?? doc.token),
      wikiToken: doc.token,
      spaceId,
      title: n.title,
    };
  };

  const stripTitle = (t) =>
    String(t || '')
      .replace(/\s*[-–—|]\s*(飞书文档|Feishu|Lark|Docs?).*$/i, '')
      .trim();

  try {
    const doc = parseDoc();
    if (!doc) {
      return { ok: false, abort: 'unavailable', message: '当前 URL 不是 docx/docs/wiki 文档。' };
    }

    // 登录壳：passport 跳转
    if (/(?:login|passport|accounts|sso)/i.test(location.href)) {
      return { ok: false, abort: 'need-login', message: '页面位于登录入口。' };
    }

    let resolved;
    try {
      resolved = await resolveObj(doc);
    } catch (e) {
      if (e?.abort === 'need-login') {
        return { ok: false, abort: 'need-login', message: '需要登录才能解析文档。' };
      }
      return { ok: false, abort: 'unavailable', message: e?.message || '解析文档失败。' };
    }

    const wikiPart = resolved.wikiToken
      ? `&wiki_space_id=${resolved.spaceId ?? ''}&container_type=wiki2.0&container_id=${resolved.wikiToken}`
      : '';

    let first;
    try {
      first = await getJson(
        `/space/api/docx/pages/client_vars?id=${resolved.objToken}&mode=1&limit=239${wikiPart}`
      );
    } catch (e) {
      if (e?.abort === 'need-login') {
        return { ok: false, abort: 'need-login', message: '需要登录才能拉取文档块。' };
      }
      return { ok: false, abort: 'unavailable', message: e?.message || 'client_vars 请求失败。' };
    }

    if (first?.code != null && first.code !== 0) {
      const msg = String(first.msg || first.message || `code=${first.code}`);
      if (/login|登录|auth|401|403|permission|权限|not.?logged/i.test(msg) || first.code === 5) {
        return { ok: false, abort: 'need-login', message: msg };
      }
      return { ok: false, abort: 'unavailable', message: `client_vars 失败：${msg}` };
    }

    const initial = pageData(first);
    if (!initial) {
      return { ok: false, abort: 'unavailable', message: 'client_vars 缺少有效分页数据。' };
    }
    const data = { ...initial };
    const blockMap = { ...(data.block_map ?? {}) };
    const skipped = new Set(
      Array.isArray(data.skip_blocks) ? data.skip_blocks.map(String) : []
    );
    const sequence = Array.isArray(data.block_sequence)
      ? data.block_sequence.map(String)
      : [];
    const seqSeen = new Set(sequence);
    const mergeSeq = (pd) => {
      if (!Array.isArray(pd.block_sequence)) return;
      for (const s of pd.block_sequence) {
        const id = String(s);
        if (!seqSeen.has(id)) {
          seqSeen.add(id);
          sequence.push(id);
        }
      }
    };

    let cursor = data.cursor ?? '';
    let nextCursors = data.next_cursors;
    let hasMore = Boolean(data.has_more);
    const gaps = [];
    const rootBlockId =
      Object.entries(blockMap).find(([, e]) => {
        const t = e?.data?.type ?? e?.type;
        return t === 'page';
      })?.[0] ?? resolved.objToken;

    let winner = '';
    const requestedPages = new Set();
    while (hasMore) {
      const next = firstCursorOf(nextCursors);
      const variants = [];
      const push = (tag, q, c) => {
        if (c) variants.push({ tag, q: `${q}&cursor=${encodeURIComponent(c)}&limit=239` });
      };
      push('m1', 'mode=1', cursor);
      push('m1n', 'mode=1', next);
      push('prid', `mode=4&paging_root_id=${rootBlockId}`, cursor);
      push('bidn', `mode=4&block_id=${rootBlockId}`, next);
      push('bid', `mode=4&block_id=${rootBlockId}`, cursor);
      const tryOrder = winner
        ? [...variants.filter((v) => v.tag === winner), ...variants.filter((v) => v.tag !== winner)]
        : variants;
      let pd = null;
      for (const v of tryOrder) {
        const requestKey = `${v.tag}:${v.q}`;
        if (requestedPages.has(requestKey)) continue;
        requestedPages.add(requestKey);
        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            const page = await getJson(
              `/space/api/docx/pages/client_vars?id=${resolved.objToken}&${v.q}${wikiPart}`
            );
            const cand = pageData(page);
            if (!cand) break;
            const fresh = Object.keys(cand.block_map || {}).filter((id) => !(id in blockMap)).length;
            const nextCursor = cand.cursor ?? firstCursorOf(cand.next_cursors);
            if (fresh > 0 || !cand.has_more || (nextCursor && nextCursor !== cursor && nextCursor !== next)) {
              pd = cand;
              winner = v.tag;
            }
            break;
          } catch (error) {
            if (attempt === 2) break;
            await sleep(100 * (attempt + 1));
          }
        }
        if (pd) break;
      }
      if (!pd) {
        gaps.push({
          category: 'pagination',
          blockId: rootBlockId,
          reason: tryOrder.length ? '服务端仍声明有更多正文块，但分页请求无法继续推进。' : '服务端仍声明有更多正文块，但未返回可用游标。',
        });
        break;
      }
      mergeBlockMap(blockMap, pd.block_map || {});
      mergeSeq(pd);
      for (const s of pd.skip_blocks || []) skipped.add(String(s));
      hasMore = Boolean(pd.has_more);
      cursor = pd.cursor ?? '';
      nextCursors = pd.next_cursors;
      if (hasMore && !cursor && !firstCursorOf(nextCursors)) {
        gaps.push({ category: 'pagination', blockId: rootBlockId, reason: '服务端仍声明有更多正文块，但未返回可用游标。' });
        break;
      }
      await sleep(30);
    }

    const pending = [...skipped];
    const done = new Set();
    while (pending.length) {
      const bid = pending.shift();
      if (done.has(bid)) continue;
      done.add(bid);
      let subCursor = '';
      let subMore = true;
      const subCursors = new Set();
      while (subMore) {
        if (subCursors.has(subCursor)) {
          gaps.push({ category: 'subtree-pagination', blockId: bid, reason: '子块分页游标重复，无法确认已完整拉取。' });
          break;
        }
        subCursors.add(subCursor);
        let pd = null;
        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            const page = await getJson(
              `/space/api/docx/pages/client_vars?id=${resolved.objToken}&mode=4&block_id=${bid}&cursor=${encodeURIComponent(
                subCursor
              )}&limit=239${wikiPart}`
            );
            pd = pageData(page);
            break;
          } catch (error) {
            if (attempt === 2) break;
            await sleep(100 * (attempt + 1));
          }
        }
        if (!pd) {
          gaps.push({ category: 'subtree-pagination', blockId: bid, reason: '子块分页请求重试后仍失败。' });
          break;
        }
        mergeBlockMap(blockMap, pd.block_map || {});
        for (const s of pd.skip_blocks || []) {
          if (!done.has(String(s))) pending.push(String(s));
        }
        subMore = Boolean(pd.has_more);
        const nextSubCursor = pd.cursor ?? firstCursorOf(pd.next_cursors);
        if (subMore && !nextSubCursor) {
          gaps.push({ category: 'subtree-pagination', blockId: bid, reason: '子块仍有更多内容，但服务端未返回游标。' });
          break;
        }
        subCursor = nextSubCursor || '';
        await sleep(20);
      }
    }

    data.block_map = blockMap;
    data.block_sequence = sequence;

    if (!Object.keys(blockMap).length) {
      return {
        ok: false,
        abort: 'unavailable',
        message: 'client_vars 返回空 block_map。',
      };
    }

    // 标题：page 块文本 / meta / document.title
    let title = resolved.title || '';
    if (!title) {
      const pageEntry = Object.entries(blockMap).find(([, e]) => (e?.data?.type ?? e?.type) === 'page');
      const textObj = pageEntry?.[1]?.data?.text?.initialAttributedTexts?.text;
      if (typeof textObj === 'string') title = textObj;
      else if (textObj && typeof textObj === 'object') {
        title = Object.keys(textObj)
          .sort((a, b) => Number(a) - Number(b))
          .map((k) => textObj[k])
          .join('');
      }
    }
    if (!title) title = stripTitle(document.title) || resolved.objToken;

    return {
      ok: true,
      data,
      objToken: resolved.objToken,
      title: stripTitle(title) || resolved.objToken,
      host: doc.host,
      blockCount: Object.keys(blockMap).length,
      gaps,
      paginationComplete: !hasMore && gaps.length === 0,
    };
  } catch (e) {
    return {
      ok: false,
      abort: e?.abort || 'unavailable',
      message: e?.message || String(e),
    };
  }
}
'''


def evaluate_client_vars(page, *, timeout_ms: float | None = 180_000):
    """在已打开的飞书文档页拉取完整 client_vars。"""
    # Playwright Python 的 evaluate 无 timeout 参数；用默认超时覆盖
    prev = None
    try:
        prev = page.context._timeout_settings.default_timeout if hasattr(page.context, "_timeout_settings") else None
    except Exception:
        prev = None
    if timeout_ms is not None and timeout_ms > 0:
        try:
            page.set_default_timeout(timeout_ms)
        except Exception:
            pass
    try:
        if timeout_ms is not None and timeout_ms > 0:
            # evaluate itself has no Playwright timeout; bound the in-page promise.
            expression = "() => Promise.race([(" + FETCH_CLIENT_VARS_FROM_PAGE_JS + ")(), " + (
                "new Promise(resolve => setTimeout(() => resolve({ok:false,abort:'timeout'}), "
                + str(int(timeout_ms)) + "))])")
            return page.evaluate(expression)
        return page.evaluate(FETCH_CLIENT_VARS_FROM_PAGE_JS)
    finally:
        if timeout_ms is not None and timeout_ms > 0:
            try:
                # 恢复常用默认 30s，避免拖累后续操作
                page.set_default_timeout(30_000 if prev is None else prev)
            except Exception:
                pass



def media_download_urls(host, token, mount_token="", *, is_image=True, width=None, height=None):
    """媒体下载候选 URL（对齐 Node mediaDownloadUrls）。"""
    labels = str(host or "").split(".")
    base = host or ""
    import re
    if re.search(r"(^|\.)feishu\.cn$", str(host or ""), re.I):
        base = "feishu.cn"
    elif re.search(r"(^|\.)larksuite\.com$", str(host or ""), re.I):
        base = "larksuite.com"
    elif len(labels) >= 3:
        base = ".".join(labels[1:])
    ds = f"internal-api-drive-stream.{base}"
    from urllib.parse import quote
    mnt = quote(str(mount_token or ""), safe="")
    origin_host = host or base
    all_url = f"https://{ds}/space/api/box/stream/download/all/{token}/?mount_node_token={mnt}"
    # 公开文档常对 /download/all 返回 403，同源 preview 与 drive-stream preview 可匿名拉取
    preview_same = (
        f"https://{origin_host}/space/api/box/stream/download/preview/{token}/?preview_type=16"
    )
    preview_drive = (
        f"https://{ds}/space/api/box/stream/download/preview/{token}/?mount_node_token={mnt}"
    )
    if not is_image:
        return [preview_same, preview_drive, all_url]
    w = int(float(width)) if width and float(width) > 0 else 2560
    h = int(float(height)) if height and float(height) > 0 else 2560
    cover = (
        f"https://{ds}/space/api/box/stream/download/v2/cover/{token}/"
        f"?fallback_source=1&height={h}&mount_node_token={mnt}&mount_point=docx_image&policy=equal&width={w}"
    )
    return [preview_same, cover, preview_drive, all_url]
