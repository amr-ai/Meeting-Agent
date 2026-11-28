const { readFile } = require('node:fs/promises');
const { dirname, join } = require('node:path');

const initialized = new WeakSet();
const policy = [
  "default-src 'none'", "script-src 'none'", "style-src 'unsafe-inline'",
  "img-src https://github.githubassets.com https://avatars.githubusercontent.com",
  "form-action 'none'", "base-uri 'none'", "frame-ancestors 'none'",
  'sandbox allow-same-origin allow-top-navigation-by-user-activation',
].join('; ');

module.exports.default = async ({page}) => {
  const context = page.context();
  if (initialized.has(context)) return;
  const manifest = process.env.MEETING_BROWSER_DOCUMENTS;
  await context.route('**/*', async route => {
    try {
      const request = route.request();
      if (request.method() !== 'GET' || request.frame().parentFrame()) {
        return await route.abort('blockedbyclient');
      }
      const url = new URL(request.url());
      url.hash = '';
      const {documents, assets, styles} = JSON.parse(await readFile(manifest, 'utf8'));
      const file = request.isNavigationRequest() && Object.hasOwn(documents, url.href) ? documents[url.href] : '';
      if (typeof file === 'string' && /^page-[0-9]+\.html$/.test(file)) {
        const directory = dirname(manifest);
        const html = await readFile(join(directory, file), 'utf8');
        const sheets = Object.hasOwn(styles, url.href) ? styles[url.href] : [];
        const markup = (await Promise.all(sheets.map(async sheet => {
          if (!/^asset-[0-9]+\.bin$/.test(sheet)) return '';
          const css = await readFile(join(directory, sheet), 'utf8');
          // Treat assets only as CSS, even if an unexpected literal closing tag appears.
          return '<style>' + css.replace(/<\/style/gi, match => '\\3c ' + match.slice(1)) + '</style>';
        }))).join('');
        const head = html.search(/<\/head\s*>/i);
        const body = head < 0 ? html + markup : html.slice(0, head) + markup + html.slice(head);
        return await route.fulfill({
          body,
          headers: {
            'content-type': 'text/html; charset=utf-8',
            'content-security-policy': policy,
            'referrer-policy': 'no-referrer',
            'x-content-type-options': 'nosniff',
          },
        });
      }
      if (!request.isNavigationRequest() && Object.hasOwn(assets, url.href)) {
        const asset = assets[url.href];
        const kind = request.resourceType();
        const approved = kind === 'image' && /^image\/(?:png|jpeg|webp|gif|avif)$/.test(asset.type)
          && ['github.githubassets.com', 'avatars.githubusercontent.com'].includes(url.hostname);
        if (approved && /^asset-[0-9]+\.bin$/.test(asset.file)) {
          return await route.fulfill({path: join(dirname(manifest), asset.file), headers: {
            'content-type': asset.type, 'access-control-allow-origin': '*', 'x-content-type-options': 'nosniff',
          }});
        }
      }
    } catch {
      // The browser stays offline if a document or its manifest cannot be read.
    }
    await route.abort('blockedbyclient').catch(() => {});
  });
  initialized.add(context);
};
