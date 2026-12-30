// Disposable local Chrome profile. Run with RUN_BROWSER=1 pytest tests/test_e2e.py
import {spawn} from 'node:child_process'
import {readFile, mkdtemp, rm} from 'node:fs/promises'
import {once} from 'node:events'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {setTimeout as sleep} from 'node:timers/promises'
import assert from 'node:assert/strict'

const profile = await mkdtemp(join(tmpdir(), 'aftercheck-chrome-'))
const app = 'http://127.0.0.1:8090/'
const docs = 'http://127.0.0.1:18132/docs'
const child = spawn(process.env.CHROME_BIN || 'google-chrome', [
  '--headless', '--no-first-run', '--disable-background-networking', '--disable-sync',
  '--disable-default-apps', '--disable-extensions', '--disable-component-update',
  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
  '--user-data-dir=' + profile, '--remote-debugging-port=0', 'about:blank'
], {stdio: ['ignore', 'ignore', 'pipe'], env: {HOME: profile, PATH: process.env.PATH}})

async function waitForPage() {
  // Only collect diagnostics before navigating or setting the test session.
  let startupLog = ''
  const capture = chunk => { startupLog = (startupLog + chunk).slice(-2048) }
  child.stderr.on('data', capture)
  try {
    await once(child, 'spawn')
    const deadline = performance.now() + 20_000
    while (performance.now() < deadline) {
      if (child.exitCode !== null || child.signalCode !== null) {
        throw Error(`Chrome exited during startup (${child.signalCode ?? child.exitCode})\n${startupLog}`)
      }
      try {
        const file = await readFile(join(profile, 'DevToolsActivePort'), 'utf8')
        const port = Number(file.split('\n')[0])
        if (port) {
          const response = await fetch(`http://127.0.0.1:${port}/json/list`, {
            signal: AbortSignal.timeout(1000)
          })
          if (response.ok) {
            const page = (await response.json()).find(tab => tab.type === 'page')
            if (page?.webSocketDebuggerUrl) return page.webSocketDebuggerUrl
          }
        }
      } catch (error) {
        // Chrome may publish its port before the endpoint accepts connections.
        if (error.code !== 'ENOENT' && error.cause?.code !== 'ECONNREFUSED' &&
            error.name !== 'TimeoutError') throw error
      }
      await sleep(100)
    }
    throw Error(`Chrome did not expose a page within 20 seconds\n${startupLog}`)
  } finally {
    child.stderr.off('data', capture)
    child.stderr.resume()
  }
}

try {
  const socket = new WebSocket(await waitForPage())
  await once(socket,'open')
  let id=0
  const pending=new Map()
  const traffic=[]
  socket.onmessage = ({data}) => {
    const msg=JSON.parse(data)
    if (msg.method?.startsWith('Network.')) traffic.push(data)
    if (pending.has(msg.id)) {
      const resolve=pending.get(msg.id)
      pending.delete(msg.id)
      resolve(msg.result)
    }
  }
  function call(method,params={}) {
    return new Promise(resolve=>{
      pending.set(++id,resolve)
      socket.send(JSON.stringify({id,method,params}))
    })
  }
  async function evaluate(expression) {
    const res=await call('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true})
    assert(!res.exceptionDetails)
    return res.result.value
  }
  async function until(expression) {
    for(let i=0;i<50;i++) {
      await sleep(50)
      if(await evaluate(expression)) return
    }
    throw Error('Local page timed out')
  }
  await call('Network.enable')
  await call('Network.setCookie',{url:app,name:'session',httpOnly:true,value:process.env.COURSE_SESSION})
  await call('Page.navigate',{url:app})
  await until('document.querySelector("button") !== null')
  await evaluate('document.querySelector("button").click()')
  await until('document.body.textContent==="Enrolled"')
  async function inspect() {
    const state = await evaluate(`(async()=>[document.documentElement.outerHTML,localStorage,sessionStorage,
      await indexedDB.databases(),await caches.keys(),await navigator.serviceWorker.getRegistrations()])()`)
    assert(!/ac_[a-f0-9]{16}\./.test(JSON.stringify(state)))
    assert.deepEqual(state.slice(1),[{}, {}, [], [], []])
  }
  await inspect()
  await call('Page.navigate',{url:docs})
  await until('document.title==="AfterCheck API"')
  await inspect()
  assert(await evaluate('!document.querySelector("script,input,textarea,form,button")'))
  assert(!/ac_[a-f0-9]{16}\./.test(traffic.join('')))
  assert(!traffic.some(t=>t.includes('/v1/events')))
  socket.close()
} finally {
  if(child.pid && child.exitCode===null && child.signalCode===null) {
    child.kill()
    await once(child,'exit')
  }
  await rm(profile,{recursive:true,force:true,maxRetries:3})
}
