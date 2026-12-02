// ↑ ↑ ↓ ↓ ← → ← → B A  —  a tribute to MDIK.
// Entering the Konami code anywhere on the site asks the server for the hidden
// tournament's link (see tournaments/easter_egg.py) and shows it in a popup.

const SEQUENCE = [
  'ArrowUp', 'ArrowUp', 'ArrowDown', 'ArrowDown',
  'ArrowLeft', 'ArrowRight', 'ArrowLeft', 'ArrowRight', 'b', 'a',
]

let progress = 0
let open = false

function isTyping (target) {
  return target && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))
}

function confetti () {
  const pieces = ['🏆', '🎉', '🐱', '✨', '🎤']
  for (let i = 0; i < 40; i++) {
    const el = document.createElement('span')
    el.className = 'konami-confetti'
    el.textContent = pieces[i % pieces.length]
    el.style.left = `${Math.random() * 100}vw`
    el.style.animationDelay = `${Math.random() * 0.6}s`
    el.style.fontSize = `${16 + Math.random() * 20}px`
    document.body.appendChild(el)
    setTimeout(() => el.remove(), 3500)
  }
}

function showPopup (data) {
  const link = data.url
    ? `<a class="btn btn-warning btn-lg mt-3" href="${encodeURI(data.url)}">Vstúpiť do tajného turnaja →</a>`
    : ''
  const overlay = document.createElement('div')
  overlay.className = 'konami-overlay'
  overlay.innerHTML = `
    <div class="konami-card" role="dialog" aria-modal="true" aria-label="MDIK">
      <button type="button" class="konami-close" aria-label="Zavrieť">&times;</button>
      <div class="konami-title">MDIK</div>
      <p class="mb-0">↑ ↑ ↓ ↓ ← → ← → B A</p>
      <p class="mt-3 mb-0">Našiel si tajomstvo. Táto inštancia Tabbycatu vznikla s láskou z MDIKu.</p>
      ${link}
    </div>`
  const close = () => { overlay.remove(); open = false }
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay || e.target.classList.contains('konami-close')) close()
  })
  document.addEventListener('keydown', function onEsc (e) {
    if (e.key === 'Escape') { close(); document.removeEventListener('keydown', onEsc) }
  })
  document.body.appendChild(overlay)
  confetti()
}

async function trigger () {
  if (open) return
  open = true
  let data = { url: null }
  try {
    const response = await fetch('/konami/', { credentials: 'same-origin' })
    if (response.ok) data = await response.json()
  } catch (e) { /* no link then, still show the tribute */ }
  showPopup(data)
}

const style = document.createElement('style')
style.textContent = `
  .konami-overlay { position: fixed; inset: 0; z-index: 2000; display: flex; align-items: center;
    justify-content: center; padding: 16px; background: rgba(0, 0, 0, .65); animation: konami-fade .3s ease; }
  .konami-card { position: relative; max-width: 420px; width: 100%; padding: 2rem; border-radius: 1rem;
    text-align: center; color: #fff; background: linear-gradient(135deg, #1b1b2f, #3a1c5c);
    box-shadow: 0 20px 60px rgba(0, 0, 0, .5); animation: konami-pop .4s cubic-bezier(.16, 1, .3, 1); }
  .konami-title { font-size: 3.5rem; font-weight: 900; letter-spacing: .3rem; color: #ffd54f; }
  .konami-close { position: absolute; top: .5rem; right: .75rem; border: 0; background: none;
    color: #fff; font-size: 1.75rem; line-height: 1; opacity: .7; }
  .konami-close:hover { opacity: 1; }
  .konami-confetti { position: fixed; top: -40px; z-index: 2001; pointer-events: none;
    animation: konami-fall 3s linear forwards; }
  @keyframes konami-fade { from { opacity: 0 } }
  @keyframes konami-pop { from { transform: scale(.6); opacity: 0 } }
  @keyframes konami-fall { to { transform: translateY(110vh) rotate(540deg) } }
`
document.head.appendChild(style)

document.addEventListener('keydown', (e) => {
  if (isTyping(e.target)) return
  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key
  if (key === SEQUENCE[progress]) {
    progress++
    if (progress === SEQUENCE.length) {
      progress = 0
      trigger()
    }
  } else {
    progress = key === SEQUENCE[0] ? 1 : 0
  }
})
