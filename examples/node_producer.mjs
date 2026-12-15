// Minimal Node/TypeScript producer for notifierd.
//
//   node examples/node_producer.mjs
//
// Keep one TCP connection for the lifetime of the agent process.  When the
// process dies the socket closes and the daemon removes this producer, so the
// light cannot stay stuck on "busy".
import net from 'node:net'

const HOST = '127.0.0.1'
const PORT = Number(process.env.AGENT_NOTIFIER_PORT || 7521)
const SOURCE = 'example-node'
const AGENT = 'example-node'

const socket = net.connect({ host: HOST, port: PORT })
socket.setEncoding('utf8')

const send = (payload) => socket.write(`${JSON.stringify(payload)}\n`)

socket.on('connect', () => {
  send({ op: 'theme', agent: AGENT, color: '#FF00AA' })
  send({ op: 'state', state: 'busy', source: SOURCE, agent: AGENT, detail: 'node example' })
  console.log('busy for 3 s ...')
  setTimeout(() => {
    send({ op: 'state', state: 'done', source: SOURCE, agent: AGENT, hold_ms: 8000, persist: true })
    console.log('done; closing in 1 s')
    setTimeout(() => socket.end(), 1000)
  }, 3000)
})

socket.on('error', (error) => {
  console.error(`notifier unavailable: ${error.message}`)
  process.exitCode = 1
})
