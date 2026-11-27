const { readFile } = require('node:fs/promises');
const { dirname, join } = require('node:path');

const initialized = new WeakSet();
const policy = [
  "default-src 'none'", "script-src 'none'", "style-src 'unsafe-inline'",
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
      if (request.method() !== 'GET' || !request.isNavigationRequest() || request.frame().parentFrame()) {
        return await route.abort('blockedbyclient');
      }
      const url = new URL(request.url());
      url.hash = '';
      const documents = JSON.parse(await readFile(manifest, 'utf8'));
      const file = Object.hasOwn(documents, url.href) ? documents[url.href] : '';
      if (typeof file === 'string' && /^page-[0-9]+\.html$/.test(file)) {
        return await route.fulfill({
          path: join(dirname(manifest), file),
          headers: {
            'content-type': 'text/html; charset=utf-8',
            'content-security-policy': policy,
            'referrer-policy': 'no-referrer',
            'x-content-type-options': 'nosniff',
          },
        });
      }
    } catch {
      // The browser stays offline if a document or its manifest cannot be read.
    }
    await route.abort('blockedbyclient').catch(() => {});
  });
  initialized.add(context);
};
