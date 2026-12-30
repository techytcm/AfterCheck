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
let startupError
let stderr = ''
child.on('error', error => { startupError = error })
child.stderr.setEncoding('utf8')
child.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-4000) })
try {
  let port
  for (let i=0; i<100 && !port; i++) {
    if (startupError) throw startupError
    if (child.exitCode !== null || child.signalCode !== null) {
      throw Error(`Chrome exited before DevTools became available: ${stderr.trim()}`)
    }
    await sleep(100)
    try { port = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0] } catch {}
  }
  if (!port) throw Error(`Chrome did not expose DevTools within 10 seconds: ${stderr.trim()}`)
  const tabs = await (await fetch('http://127.0.0.1:'+port+'/json/list')).json()
  const socket = new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl)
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
  if(child.exitCode===null && child.signalCode===null && child.kill()) await once(child,'exit')
  await rm(profile,{recursive:true,force:true,maxRetries:3})
}
