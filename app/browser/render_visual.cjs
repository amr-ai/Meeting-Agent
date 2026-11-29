const { chromium } = require('playwright');

(async () => {
  const chunks = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    if (size > 100000) throw new Error('size');
    chunks.push(chunk);
  }
  const browser = await chromium.launch({
    channel: 'chrome-for-testing', headless: true, chromiumSandbox: true,
    args: ['--disable-background-networking', '--disable-quic',
      '--host-resolver-rules=MAP * ~NOTFOUND', '--proxy-server=http://127.0.0.1:9',
      '--proxy-bypass-list=<-loopback>', '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'],
  });
  try {
    const page = await browser.newPage({
      viewport: { width: 1280, height: 720 }, offline: true, javaScriptEnabled: false, acceptDownloads: false,
    });
    await page.route('**/*', route => route.abort());
    await page.setContent(Buffer.concat(chunks).toString('utf8'), { timeout: 5000 });
    const overflow = await page.evaluate(() => {
      const section = document.querySelector('section');
      const boundary = document.querySelector('main').getBoundingClientRect();
      return section.getBoundingClientRect().bottom > boundary.bottom - 26 ||
        [...document.querySelectorAll('.diagram .item, td, th, pre')].some(
          element => element.scrollHeight > element.clientHeight + 2 || element.scrollWidth > element.clientWidth + 2);
    });
    if (overflow) throw new Error('overflow');
    process.stdout.write(await page.screenshot({ animations: 'disabled', timeout: 5000 }));
  } finally {
    await browser.close();
  }
})().catch(error => {
  process.stderr.write(error.message === 'overflow' ? 'overflow' : 'render_failed');
  process.exitCode = 1;
});
