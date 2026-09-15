const API = 'https://ehm.rizhaosteel.com/device/material/material/api/online/get/page'

async function check() {
  const body = JSON.stringify({ currentPage: 1, pageSize: 5, matNameSpec: '层冷辊道' })
  const resp = await fetch(API, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json;charset=UTF-8' },
    body,
    signal: AbortSignal.timeout(60000),
  })
  const data = await resp.json()
  const rows = data.data?.rows || []
  console.log('Got', rows.length, 'rows\n')

  for (let i = 0; i < Math.min(3, rows.length); i++) {
    const r = rows[i]
    const seg = (r.nodePath || '').split('/')
    console.log(`--- ${seg[4]}/${seg[5]} (${(r.matNameSpec || '').slice(0, 20)}) ---`)
    console.log('  rollKm:', JSON.stringify(r.rollKm))
    console.log('  accRollQty:', JSON.stringify(r.accRollQty))
    console.log('  rollQty:', JSON.stringify(r.rollQty))
    console.log('  theoryRollQty:', JSON.stringify(r.theoryRollQty))
    console.log('  curDia:', JSON.stringify(r.curDia))
    console.log('  loadDur:', JSON.stringify(r.loadDur))
    console.log('  onlineDuration:', JSON.stringify(r.onlineDuration))
    console.log('  actualReplaceCyc:', JSON.stringify(r.actualReplaceCyc))
    console.log('  thrSteelQty:', JSON.stringify(r.thrSteelQty))
    console.log('  rollCode:', JSON.stringify(r.rollCode))
    console.log()
  }
}
check().catch(e => console.error(e.message))
