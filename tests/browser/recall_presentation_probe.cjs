const { chromium } = require('playwright');
const readline = require('node:readline');

async function run() {
  const input = readline.createInterface({input: process.stdin});
  const browser = await chromium.launch({channel: 'chrome-for-testing'});
  try {
    const page = await browser.newPage({ignoreHTTPSErrors: true, viewport: {width: 1280, height: 720}});
    let bytes = 0, frames = 0, redeemMs = 0, readyMs = 0;
    let start;
    const redemption = new Map();
    page.on('request', req => {
      if (new URL(req.url()).pathname.endsWith('/redeem')) redemption.set(req, performance.now());
    });
    page.on('response', resp => {
      if (redemption.has(resp.request())) {
        redeemMs = performance.now() - redemption.get(resp.request());
        redemption.delete(resp.request());
      }
    });
    page.on('websocket', socket => {
      socket.on('framereceived', ({payload}) => {
        if (typeof payload === 'string') {
          if (JSON.parse(payload).type === 'ready') readyMs = performance.now() - start;
        } else {
          bytes += payload.byteLength;
          frames++;
        }
      });
    });
    console.log('listening');
    for await (const command of input) {
      if (command === 'quit') break;
      if (command.startsWith('https://')) {
        start = performance.now();
        await page.goto(command);
        await page.waitForFunction(() => document.querySelector('#status').textContent.includes('Waiting for the browser'));
        if (new URL(page.url()).hash) throw Error('Bootstrap fragment retained');
        console.log('ready');
      } else if (command === 'metrics') {
        console.log(JSON.stringify({bytes, frames, redeemMs, readyMs}));
      } else if (command === 'ended') {
        await page.waitForFunction(() => document.querySelector('#status').textContent === 'Presentation ended or unavailable'
          && !document.querySelector('#viewport img'));
        console.log('ended');
      } else {
        if (command === 'reload') await page.reload();
        await page.waitForFunction(() => {
          const img = document.querySelector('#viewport img');
          return img?.naturalWidth === 1280 && img.naturalHeight === 720 && document.visibilityState === 'visible';
        });
        if (await page.locator('audio,video,button,input').count()) throw Error('Unexpected viewer controls');
        console.log(command);
      }
    }
  } finally {
    input.close();
    await browser.close();
  }
}

run().catch(error => { process.stderr.write(error.name + '\n'); process.exitCode = 1; });
