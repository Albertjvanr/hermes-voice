// Deliberately small Markdown subset. Only fixed tags; all input stays in text nodes.
function inline(doc, parent, text) {
  let start = 0
  for (const match of text.matchAll(/\*\*([^*\n]+)\*\*|__([^_\n]+)__|`([^`\n]+)`/g)) {
    parent.append(text.slice(start, match.index))
    const span = doc.createElement(match[3] ? 'code' : 'strong')
    span.textContent = match[1] || match[2] || match[3]
    parent.append(span)
    start = match.index + match[0].length
  }
  parent.append(text.slice(start))
}

function blocks(doc, row, text) {
  let list, listType, paragraph
  const lines = text.split(/\r\n?|\n/)
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim()
    const fence = line.match(/^(```|~~~)[\w+-]*$/)
    if (fence) {
      const start = ++i
      while (i < lines.length && lines[i].trim() !== fence[1]) i++
      const pre = doc.createElement('pre')
      pre.textContent = lines.slice(start, i).join('\n')
      row.append(pre)
      list = paragraph = null
      continue
    }
    if (!line || /^[-*_—–=─═\s]{3,}$/.test(line)) {
      list = paragraph = null
      continue
    }
    const bullet = line.match(/^(?:([-+*•])|(\d{1,3})[.)])\s+(.+)$/)
    if (bullet) {
      paragraph = null
      const type = bullet[2] ? 'ol' : 'ul'
      if (!list || type !== listType) {
        list = doc.createElement(type)
        if (bullet[2]) list.start = Number(bullet[2])
        listType = type
        row.append(list)
      }
      const item = doc.createElement('li')
      inline(doc, item, bullet[3])
      list.append(item)
      continue
    }
    list = null
    const heading = line.match(/^#{1,6}\s+(.+)$/)
    const name = (heading?.[1] || line).match(/^(?:\*\*([^*]+)\*\*|__([^_]+)__)(:?)$/)
    if (heading || name) {
      paragraph = null
      const title = doc.createElement('h3')
      if (name) title.textContent = (name[1] || name[2]) + name[3]
      else inline(doc, title, heading[1])
      row.append(title)
      continue
    }
    if (!paragraph) {
      paragraph = doc.createElement('p')
      row.append(paragraph)
    } else paragraph.append('\n')
    inline(doc, paragraph, line)
  }
}

export function lineEl(mode, role, text, doc = document) {
  const structured = role === 'assistant' && mode !== 'live' && /[\r\n]|^(?:#{1,6}|[-+*•]|\d{1,3}[.)])\s/.test(text)
  const row = doc.createElement(structured ? 'div' : 'p')
  const speaker = doc.createElement('b')
  speaker.textContent = role === 'user' ? 'You' : mode === 'quick' || mode === 'live' ? 'Hermes' : 'Hermes'
  row.append(speaker, ' ')
  if (structured) {
    row.className = 'reply'
    blocks(doc, row, text)
  } else if (role === 'assistant' && mode !== 'live') inline(doc, row, text)
  else row.append(text)
  return row
}
