// Node.js server only
const base = new URL(process.env.AFTERCHECK_URL)
if (base.username || base.password || (base.protocol !== 'https:' &&
    !(base.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(base.hostname)))) {
  throw Error('Invalid service URL')
}
async function track(data, key = process.env.AFTERCHECK_API_KEY) {
  const response = await fetch(new URL('/v1/events', base), {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(5000),
    headers: {'content-type': 'application/json', authorization: 'Bearer ' + key},
    body: JSON.stringify(data)
  })
  if (!response.ok) throw Error('AfterCheck HTTP ' + response.status)
  console.log(await response.json())
}
await track({event:'payment.success',reference:'order-1042-line-1',event_id:'payment-1042-line-1-paid',metadata:{course_id:'python-101'}})
await track({event:'course.enrolled',reference:'order-1042-line-1',event_id:'enrollment-8831-created'})
await track({event:'order.paid',reference:'order-2873',event_id:'order-2873-paid',expect:'shipment.created',timeout_seconds:300}, process.env.AFTERCHECK_INLINE_KEY)
