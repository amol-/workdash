import { spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';

const [browser, profile, url] = process.argv.slice(2);
const chrome = spawn(browser, [
  '--headless', '--no-sandbox', '--disable-gpu', '--no-first-run',
  '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank',
], { stdio: 'ignore' });
try {
  let port;
  for (let i = 0; i < 100; i++) {
    try {
      port = (await readFile(`${profile}/DevToolsActivePort`, 'utf8')).split('\n')[0];
      break;
    } catch {
      await new Promise(resolve => setTimeout(resolve, 100));
    }
  }
  if (!port) throw new Error('Browser failed to start');
  const targets = await (await fetch(`http://127.0.0.1:${port}/json`)).json();
  const socket = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl);
  await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
  let id = 0;
  const pending = new Map();
  socket.onmessage = ({ data }) => {
    const message = JSON.parse(data);
    if (pending.has(message.id)) {
      const [resolve, reject] = pending.get(message.id);
      pending.delete(message.id);
      message.error ? reject(new Error(message.error.message)) : resolve(message.result);
    }
  };
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const request = ++id;
    pending.set(request, [resolve, reject]);
    socket.send(JSON.stringify({ id: request, method, params }));
  });
  await send('Page.navigate', { url });
  // The page finishes by hiding its loading line, or by showing its error state.
  let state = null;
  for (let i = 0; i < 100 && !state; i++) {
    const result = await send('Runtime.evaluate', {
      expression: `(() => {
        if (document.readyState !== 'complete') return null;
        const error = document.getElementById('error');
        if (!error) return null;
        if (!error.hidden) return { error: error.textContent };
        const status = document.getElementById('status');
        if (status && !status.hidden) return null;
        return {
          autodispatch: [...document.querySelectorAll('#autodispatch li')].map(li => li.textContent),
          recent: [...document.querySelectorAll('#recent-items li')].map(li => ({
            text: li.textContent,
            href: li.querySelector('a') ? li.querySelector('a').href : null,
          })),
          notes: [...document.querySelectorAll('p[id$="-omitted"]')]
            .filter(p => !p.hidden).map(p => p.textContent),
          images: document.images.length,
          pwned: window.pwned === true,
        };
      })()`,
      returnByValue: true,
    });
    state = result.result.value;
    if (!state) await new Promise(resolve => setTimeout(resolve, 100));
  }
  if (!state) throw new Error('Page did not reach a final state');
  console.log(JSON.stringify(state));
  socket.close();
} finally {
  chrome.kill();
}
