// Only display public stage names. Never render tool input or assistant reasoning.
const labels = {
  transcribing:['Understanding','Turning speech into text','transcribing'],
  thinking:['Thinking','Considering your request','thinking'],
  queued:['Waiting','Request queued','thinking'],
  preparing:['Preparing reply','Getting the audio ready','preparing'],
  approval:['Awaiting approval','Review the request to continue','approval'],
  weather:['Checking weather','Fetching the forecast'],
  search:['Researching','Searching public sources'],
  exchange:['Checking rates','Getting the reference rate'],
  calculate:['Calculating','Checking the numbers'],
  working:['Working','Using a tool'],
  web:['Researching','Reading a web page'],
  history:['Working','Searching conversations'],
  files:['Working','Searching files'],
  guide:['Working','Reading instructions'],
  process:['Working','Managing a process'],
  read:['Working','Reading a file'],
  edit:['Working','Editing a file'],
  command:['Working','Running a command'],
  device:['Working','Using Home Assistant'],
  verify:['Verifying','Running checks'],
  lookup_failed:['Lookup unavailable','Could not verify the result'],
}
export const label = code => Object.hasOwn(labels,code) ? labels[code] : null
// The rail indicates activity, never time remaining or an inferred sequence.
export function railStage(code) {
  if (['listening','thinking','preparing','speaking'].includes(code)) return code
  if (code === 'transcribing') return 'understanding'
  if (['search','web','weather','exchange'].includes(code)) return 'research'
  if (['approval','lookup_failed'].includes(code) || !label(code)) return null
  return 'working'
}
export function elapsed(ms) {
  return [Math.floor(ms/60000), Math.floor(ms/1000)%60].map(n=>String(n).padStart(2,'0')).join(':')
}
export function activityPanel($) {
  const box=$('steps'), log=$('stepLog'), clock=$('clock'), app=$('app')
  const rail=$('voiceRail')
  function indicate(code) {
    if (!rail) return // older HTML during an in-place asset refresh
    const stage=railStage(code)
    rail.hidden=!stage
    if (stage) rail.dataset.stage=stage
    else delete rail.dataset.stage
  }
  let began=null, timer=null, current='', last='', lastTurn=0, previous=''
  const time=()=>elapsed(Math.max(0,performance.now()-began))
  function start() {
    if (timer!==null) return
    began=performance.now(); log.replaceChildren(); last=''; current=''
    clock.textContent='00:00'; timer=setInterval(()=>{clock.textContent=time()},500)
  }
  function row(text,missed=false) {
    if (text===last) return
    last=text
    const li=document.createElement('li'), stamp=document.createElement('time')
    stamp.textContent=missed?'Offline':time()
    li.append(text,stamp); log.append(li)
    if (log.children.length>20) log.firstChild.remove()
    log.scrollTop=log.scrollHeight
  }
  function show(code,turn,missed=false) {
    const info=label(code)
    if (!info || (turn && turn<lastTurn)) return
    if (turn) lastTurn=turn
    start(); current=code
    const [title,detail,phase='working']=info
    row(title==='Working'?detail:title,missed)
    if (!missed && !['speaking','muted'].includes(app.dataset.state)) {
      app.dataset.phase=phase
      indicate(code)
      $('label').textContent=title
      $('sub').textContent=detail
    }
  }
  function state(s,info) {
    box.hidden=false
    app.dataset.phase=s
    indicate(s)
    if (s==='reconnecting') {
      previous=timer===null?'':last
      start(); row('Connection interrupted')
    } else if (info?.resumed) {
      // Recovered events are replayed into history before the reconnect marker.
    } else if (s==='thinking' && current) {
      show(current)
    } else if (s==='speaking') {
      start(); row('Speaking')
    } else if (s==='muted' && info?.quickIdle && timer!==null) {
      row('Muted'); stop()
    } else if (s==='listening' && timer!==null) {
      row('Listening'); stop()
    }
  }
  function stop() {
    clearInterval(timer); timer=null; current=''
  }
  const follow=()=>{ if (box.open) log.scrollTop=log.scrollHeight }
  const resize=typeof ResizeObserver==='function' ? new ResizeObserver(follow) : null
  resize?.observe(log)
  box.ontoggle=follow
  return {show,state,
    countdown(seconds) {
      $('sub').textContent=`Retrying · ${seconds}s left · Mic paused` + (previous?`\nLast: ${previous}`:'')
    },
    recovered(m) {
      row('Reconnected')
      if(m.busy) show(m.approval?'approval':current||'thinking',m.turn)
      else { row(app.dataset.state==='muted'?'Muted':'Listening again'); stop() }
    },
    end() {
      indicate(null)
      resize?.disconnect(); box.ontoggle=null; stop(); box.hidden=true; box.open=false; log.replaceChildren(); clock.textContent='';delete app.dataset.phase
    }
  }
}
