const { chromium } = require('playwright');
const readline = require('node:readline');

async function main() {
  const browser = await chromium.launch({channel: 'chrome-for-testing'});
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 720}});
    page.on('pageerror', error => process.stderr.write(`${error.message}\n`));
    await page.goto(process.argv[2]);
    await page.waitForFunction(() => document.querySelector('#status').textContent.includes('Waiting for the browser'));
    console.log('ready');
    const lines = readline.createInterface({input: process.stdin});
    for await (const command of lines) {
      if (command === 'quit') {
        lines.close();
        process.stdin.pause();
        break;
      }
      if (command === 'reload') await page.reload();
      if (command === 'closed') {
        await page.waitForFunction(() => document.querySelector('#status').textContent === 'Browser closed');
      } else {
        await page.waitForFunction(() => {
          const img = document.querySelector('#viewport img');
          return img?.naturalWidth === 1280 && img.naturalHeight === 720 && document.visibilityState === 'visible';
        });
      }
      if (await page.locator('audio,video,button,input').count()) throw Error('Unexpected viewer controls');
      console.log(command);
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => { process.stderr.write(`${error.message}\n`); process.exitCode = 1; });
