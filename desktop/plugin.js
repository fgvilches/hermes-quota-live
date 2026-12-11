/**
 * hermes-quota-live — panel lateral "Quota & Usage" para Hermes Desktop.
 *
 * Port de la UI de opencode-quota-gui al SDK de plugins de Hermes: no embebe
 * el dashboard original (tiene frame-ancestors 'none' y su panel nativo depende
 * de OpenCode Desktop). Todos los datos vienen del backend Python hermano
 * (/api/plugins/hermes-quota-live/snapshot y /refresh) a traves de ctx.rest.
 *
 * ESM plano, cargado SIN compilar: UI con jsx()/jsxs(), nunca sintaxis JSX.
 * Unicos imports: @hermes/plugin-sdk, react, react/jsx-runtime.
 */

import { cn, haptic, host, icons, Tip, useQuery, useQueryClient, useValue } from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'hermes-quota-live'
const POLL_MS = 30000
const RANGES = [
  { id: '24h', label: '24 h' },
  { id: '7d', label: '7 d' },
  { id: '30d', label: '30 d' },
  { id: 'lifetime', label: 'All' }
]
const TABS = [
  { id: 'quota', label: 'Quota' },
  { id: 'analytics', label: 'Analytics' },
  { id: 'models', label: 'Models' },
  { id: 'about', label: 'Info' }
]

const EMPTY = {
  generatedAt: null,
  source: 'hermes',
  opencode: { connected: false },
  quota: { cards: [] },
  providers: [],
  prefs: { hidden: [], shown: [] },
  analytics: { range: '7d', totalTokens: 0, cacheRead: 0, input: 0, reasoning: 0, output: 0, daily: [], projects: [] },
  models: [],
  notes: []
}

// -- helpers -----------------------------------------------------------------

function num(value) {
  const n = Number(value)
  return Number.isFinite(n) ? n : 0
}

/** 1230 -> 1.2K, 1500000 -> 1.5M. */
function fmt(value) {
  const n = num(value)
  const abs = Math.abs(n)
  if (abs >= 1e9) return `${(n / 1e9).toFixed(1).replace(/\.0$/, '')}B`
  if (abs >= 1e6) return `${(n / 1e6).toFixed(1).replace(/\.0$/, '')}M`
  if (abs >= 1e3) return `${(n / 1e3).toFixed(1).replace(/\.0$/, '')}K`
  return String(Math.round(n))
}

/** 9.35 USD -> "$9.35"; 20 CNY -> "20.00 CNY". Balances keep two decimals. */
function money(value, unit) {
  const n = Number(value)
  if (!Number.isFinite(n)) return '—'
  const text = Math.abs(n) >= 1000
    ? n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : n.toFixed(2)
  if (unit === 'USD') return `$${text}`
  return unit ? `${text} ${unit}` : text
}

/** A balance window has an amount to spend but no plan denominator: never a %. */
function isBalanceWindow(window) {
  if (!window || num(window.limit) > 0) return false
  return Number.isFinite(Number(window.remaining))
}

/** remainingPct puede venir en 0-100 (contract). Si hay used/limit, se prefiere
 *  el calculo explicito, que es mas confiable que un porcentaje precomputado. */
function pctOf(window) {
  if (!window || typeof window !== 'object') return null
  const used = num(window.used)
  const limit = num(window.limit)
  if (limit > 0 && Number.isFinite(used)) {
    return Math.max(0, Math.min(100, (1 - used / limit) * 100))
  }
  const raw = Number(window.remainingPct)
  if (!Number.isFinite(raw)) return null
  return Math.max(0, Math.min(100, raw))
}

/** Porcentaje consumido: complemento exacto de pctOf (que es el remanente). */
function pctUsed(window) {
  const free = pctOf(window)
  return free === null ? null : Math.max(0, Math.min(100, 100 - free))
}

function statusOf(window) {
  const s = typeof window?.status === 'string' ? window.status.toLowerCase() : ''
  if (/exhaust|deplet|limit|agot/.test(s)) return 'Exhausted'
  if (/low|warn|baj/.test(s)) return 'Low'
  const p = pctOf(window)
  if (p === null) return 'No data'
  if (p <= 0) return 'Agotado'
  if (p <= 20) return 'Low'
  return 'Available'
}

function countdown(iso, now) {
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return ''
  const ms = t - now
  if (ms <= 0) return 'expired'
  const mins = Math.floor(ms / 60000)
  const days = Math.floor(mins / 1440)
  const hours = Math.floor((mins % 1440) / 60)
  const minutes = mins % 60
  if (days > 0) return `in ${days} d ${hours} h`
  if (hours > 0) return `in ${hours} h ${minutes} min`
  return `in ${minutes} min`
}

function clock(iso) {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return '—'
  return d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' })
}

/** Iniciales del proveedor, sin colores hardcoded. */
function ProviderMark({ provider }) {
  const name = String(provider || '?').trim()
  const initials = name
    .split(/[\s._-]+/)
    .filter(Boolean)
    .slice(0, 2)
    .map(part => part[0].toUpperCase())
    .join('') || '?'
  return jsx('span', {
    'aria-hidden': true,
    // Inline sizing: the plugin is loaded uncompiled, so utility classes the host
    // never generated (h-6, w-6, rounded-full) would not apply.
    className: 'shrink-0 font-semibold',
    style: {
      display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
      width: 24, height: 24, minWidth: 24, flex: '0 0 24px', borderRadius: '50%',
      fontSize: initials.length > 1 ? '0.5625rem' : '0.625rem', lineHeight: 1,
      letterSpacing: initials.length > 1 ? '-0.02em' : 0, overflow: 'hidden',
      background: 'var(--ui-stroke-secondary)', color: 'var(--ui-text-primary)'
    },
    children: initials
  })
}

function SectionTitle({ children, right }) {
  return jsxs('div', {
    className: 'mb-2 flex items-center justify-between gap-2',
    children: [
      jsx('div', { className: 'text-[0.6875rem] font-semibold uppercase tracking-wide', style: { color: 'var(--ui-text-tertiary)' }, children }),
      right || null
    ]
  })
}

function Empty({ children }) {
  return jsx('div', {
    className: 'rounded-lg border border-dashed px-3 py-5 text-center text-xs leading-relaxed',
    style: { borderColor: 'var(--ui-stroke-secondary)', color: 'var(--ui-text-tertiary)' },
    children
  })
}

function Bar({ pct }) {
  const p = pct === null ? 0 : pct
  return jsx('div', {
    className: 'h-1.5 w-full overflow-hidden rounded-full',
    style: { background: 'var(--ui-stroke-secondary)' },
    children: jsx('div', {
      className: 'h-full rounded-full transition-[width] duration-300',
      style: { width: `${p}%`, background: 'var(--ui-accent)' }
    })
  })
}

function RangePicker({ value, onChange }) {
  return jsxs('div', {
    className: 'inline-flex items-center gap-0.5 rounded-md px-0.5 py-0.5',
    style: { border: '1px solid var(--ui-stroke-secondary)' },
    children: RANGES.map(r => jsx('button', {
      key: r.id,
      type: 'button',
      title: `Range: ${r.label}`,
      onClick: () => onChange(r.id),
      className: cn(
        'rounded px-1.5 py-0.5 text-[0.625rem] transition-colors',
        value === r.id ? 'font-semibold' : 'hover:text-(--ui-text-secondary)'
      ),
      style: { color: value === r.id ? 'var(--ui-accent)' : 'var(--ui-text-tertiary)' },
      children: r.label
    }))
  })
}


// -- status bar pin -----------------------------------------------------------
// Which window the status chip shows. Stored per renderer in localStorage and
// shared between the pane and the chip through the query cache. null = auto
// (the highest used percentage across every card).

const PIN_KEY = `${ID}:chip-pin`

function readPin() {
  try { return globalThis.localStorage?.getItem(PIN_KEY) || null } catch { return null }
}

function writePin(value) {
  try {
    if (value) globalThis.localStorage?.setItem(PIN_KEY, value)
    else globalThis.localStorage?.removeItem(PIN_KEY)
  } catch { /* storage unavailable: the choice lasts for this session only */ }
}

function windowKey(card, window) {
  return `${card.id || card.provider || 'card'}::${window.id || window.label || 'window'}`
}

function usePin() {
  const client = useQueryClient()
  const q = useQuery({ queryKey: [ID, 'chip-pin'], queryFn: () => readPin(), staleTime: Infinity, initialData: readPin })
  const setPin = value => {
    writePin(value)
    client.setQueryData([ID, 'chip-pin'], value || null)
  }
  return [q.data || null, setPin]
}

function pinnable(cards) {
  const out = []
  for (const card of cards) {
    for (const window of Array.isArray(card.windows) ? card.windows : []) {
      if (isBalanceWindow(window) || pctUsed(window) === null) continue
      out.push({ key: windowKey(card, window), card, window, label: `${card.label || card.provider || 'Provider'} · ${window.label || 'Window'}` })
    }
  }
  return out
}

function PinPicker({ cards, pin, onPin }) {
  const options = pinnable(cards)
  const missing = pin && !options.some(o => o.key === pin)
  return jsxs('div', { className: 'flex items-center justify-between gap-2', children: [
    jsx('span', { className: 'shrink-0 whitespace-nowrap text-[0.625rem] uppercase tracking-wide', style: { color: 'var(--ui-text-tertiary)' }, children: 'Status bar' }),
    jsxs('select', {
      value: pin || '',
      title: 'Which quota window the status bar chip shows',
      onChange: e => onPin(e.target.value || null),
      className: 'min-w-0 max-w-[70%] truncate rounded px-1.5 py-0.5 text-[0.625rem]',
      style: { background: 'var(--ui-stroke-secondary)', color: 'var(--ui-text-primary)', border: 'none' },
      children: [
        jsx('option', { value: '', children: 'Highest usage (auto)' }),
        missing ? jsx('option', { value: pin, children: 'Pinned window (not reporting)' }) : null,
        ...options.map(o => jsx('option', { key: o.key, value: o.key, children: o.label }))
      ]
    })
  ] })
}

// -- pestaña: Cuota ----------------------------------------------------------

function WindowRow({ window, now, mode, pinned, onPin }) {
  if (isBalanceWindow(window)) {
    return jsxs('div', {
      className: 'mt-2.5',
      children: [
        jsxs('div', {
          className: 'flex items-baseline justify-between gap-2 text-[0.6875rem]',
          children: [
            jsx('span', { className: 'truncate', style: { color: 'var(--ui-text-secondary)' }, children: window.label || 'Balance' }),
            jsx('span', {
              className: 'shrink-0 font-semibold tabular-nums',
              title: 'Remaining balance · no quota denominator',
              children: money(window.remaining, window.unit)
            })
          ]
        }),
        jsx('div', {
          className: 'mt-0.5 text-[0.625rem] leading-relaxed',
          style: { color: 'var(--ui-text-tertiary)' },
          children: window.note || 'account balance · no plan denominator'
        })
      ]
    })
  }
  const free = pctOf(window)
  const p = mode === 'used' ? pctUsed(window) : free
  const status = statusOf(window)
  const usedLimit = Number.isFinite(num(window.used)) && num(window.limit) > 0
    ? `${fmt(window.used)} / ${fmt(window.limit)}${window.unit ? ` ${window.unit}` : ''}`
    : ''
  const reset = countdown(window.resetAt, now)
  return jsxs('div', {
    className: 'mt-2.5',
    children: [
      jsxs('div', {
        className: 'mb-1 flex items-baseline justify-between gap-2 text-[0.6875rem]',
        children: [
          jsxs('span', { className: 'flex min-w-0 items-center gap-1', children: [
            jsx('span', { className: 'truncate', style: { color: 'var(--ui-text-secondary)' }, children: window.label || 'Window' }),
            onPin && p !== null ? jsx('button', {
              type: 'button',
              title: pinned ? 'Shown in the status bar · click to go back to auto' : 'Show this window in the status bar',
              'aria-pressed': pinned,
              onClick: onPin,
              className: cn('shrink-0 rounded px-1 text-[0.5625rem] transition-opacity', pinned ? '' : 'opacity-40 hover:opacity-100'),
              style: pinned ? { background: 'var(--ui-accent)', color: 'var(--ui-text-primary)' } : { color: 'var(--ui-text-tertiary)' },
              children: pinned ? 'in bar' : 'pin'
            }) : null
          ] }),
          jsx('span', {
            className: 'shrink-0 font-semibold tabular-nums',
            title: mode === 'used' ? 'Used percentage' : 'Free percentage',
            style: { color: free !== null && free <= 20 ? 'var(--ui-accent)' : 'var(--ui-text-primary)' },
            children: p === null ? '—' : `${Math.round(p)}% ${mode === 'used' ? 'used' : 'free'}`
          })
        ]
      }),
      jsx(Bar, { pct: p }),
      jsxs('div', {
        className: 'mt-1 flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-[0.625rem]',
        style: { color: 'var(--ui-text-tertiary)' },
        children: [
          jsx('span', { children: usedLimit || status }),
          jsxs('span', { className: 'inline-flex items-center gap-1.5', children: [
            jsx('span', { children: status }),
            reset ? jsx('span', { children: `· ${reset}` }) : null
          ] })
        ]
      })
    ]
  })
}

function QuotaCard({ card, now, mode, pin, onPin }) {
  return jsxs('div', {
    className: 'rounded-lg border p-3',
    style: { borderColor: 'var(--ui-stroke-secondary)' },
    children: [
      jsxs('div', { className: 'flex items-start gap-2.5', children: [
        jsx(ProviderMark, { provider: card.provider }),
        jsxs('div', { className: 'min-w-0 flex-1', children: [
          jsx('div', { className: 'truncate text-xs font-semibold', children: card.label || card.provider || 'Provider' }),
          jsxs('div', { className: 'mt-0.5 flex flex-wrap gap-x-2 text-[0.625rem]', style: { color: 'var(--ui-text-tertiary)' }, children: [
            card.account ? jsx('span', { children: card.account }) : null,
            card.plan ? jsx('span', { children: `· ${card.plan}` }) : null,
            card.active === false ? jsx('span', { children: '· inactive' }) : null
          ] })
        ] })
      ] }),
      (card.windows || []).map(w => {
        const key = windowKey(card, w)
        return jsx(WindowRow, {
          key: w.id || w.label || 'window', window: w, now, mode,
          pinned: pin === key,
          onPin: onPin ? () => onPin(pin === key ? null : key) : undefined
        })
      }),
      !card.windows || card.windows.length === 0
        ? jsx('div', { className: 'mt-2 text-[0.625rem]', style: { color: 'var(--ui-text-tertiary)' }, children: 'No windows reported.' })
        : null,
      card.error ? jsx('div', {
        className: 'mt-2 rounded px-2 py-1 text-[0.625rem]',
        style: { background: 'var(--ui-stroke-secondary)', color: 'var(--ui-text-secondary)' },
        children: `Error: ${card.error}`
      }) : null
    ]
  })
}

function QuotaTab({ data, now, mode, onMode }) {
  const cards = Array.isArray(data.quota?.cards) ? data.quota.cards : []
  const [pin, setPin] = usePin()

  return jsxs('div', { className: 'flex flex-col gap-3', children: [
    jsxs('div', { className: 'flex items-center justify-between gap-2', children: [
      jsx('span', { className: 'text-[0.625rem] uppercase tracking-wide', style: { color: 'var(--ui-text-tertiary)' }, children: 'Percentage' }),
      jsxs('div', { className: 'inline-flex rounded-md p-0.5', style: { background: 'var(--ui-stroke-secondary)' }, children: [
        jsx('button', {
          type: 'button',
          title: 'Show how much was used in each window',
          onClick: () => onMode('used'),
          className: cn('rounded px-2 py-0.5 text-[0.625rem] transition-colors', mode === 'used' ? 'font-semibold' : ''),
          style: mode === 'used' ? { background: 'var(--ui-accent)', color: 'var(--ui-text-primary)' } : { color: 'var(--ui-text-tertiary)' },
          children: 'Used'
        }),
        jsx('button', {
          type: 'button',
          title: 'Show how much is left in each window',
          onClick: () => onMode('free'),
          className: cn('rounded px-2 py-0.5 text-[0.625rem] transition-colors', mode === 'free' ? 'font-semibold' : ''),
          style: mode === 'free' ? { background: 'var(--ui-accent)', color: 'var(--ui-text-primary)' } : { color: 'var(--ui-text-tertiary)' },
          children: 'Free'
        })
      ] })
    ] }),
    cards.length === 0
      ? jsx(Empty, { children: 'No quota cards. Add a provider key in Hermes, or open the gear to pick the services you have.' })
      : null,
    cards.length ? jsx(PinPicker, { cards, pin, onPin: setPin }) : null,
    ...cards.map(card => jsx(QuotaCard, { key: card.id || card.provider || 'card', card, now, mode, pin, onPin: setPin }))
  ] })
}

// -- ajustes: qué servicios tengo ---------------------------------------------

/** Short English text for the backend's stable reason codes (else verbatim). */
function reasonLabel(reason) {
  if (reason === 'no-credentials') return 'no credential'
  if (reason === 'api-key-has-no-quota-endpoint') return 'API key exposes no quota'
  if (reason === 'no-antigravity-provider') return 'no Antigravity provider installed'
  if (reason === 'no-claude-binary' || reason === 'no-provider') return 'Claude Code not found'
  return reason
}

function providerHint(row) {
  if (!row) return ''
  if (row.reason) return reasonLabel(row.reason)
  const env = Array.isArray(row.env) ? row.env.join(' / ') : ''
  if (!row.hasCredential) return env ? `no key · ${env}` : 'no key'
  if (row.detail) return row.detail
  if (row.active === false) return 'no quota on this account'
  return 'connected'
}

function SettingsModal({ rows, busy, onClose, onSave }) {
  const [selected, setSelected] = useState(() => {
    const initial = {}
    for (const row of rows) initial[row.id] = row.enabled !== false
    return initial
  })
  const toggle = (id, value) => setSelected(prev => ({ ...prev, [id]: value }))
  const enabled = rows.filter(row => selected[row.id] !== false)
  const hidden = rows.filter(row => selected[row.id] === false).map(row => row.id)
  // A provider the API answered "no plan/no subscription" for is only kept if
  // the user leaves it checked: that is the explicit "I do have this" signal.
  const shown = enabled.filter(row => row.hasCredential && row.active === false).map(row => row.id)

  return jsx('div', {
    className: 'absolute inset-0 z-30 flex items-center justify-center p-3',
    style: { background: 'rgba(0, 0, 0, 0.45)' },
    onClick: event => {
      if (event.target === event.currentTarget) onClose()
    },
    children: jsxs('div', {
      role: 'dialog',
      'aria-modal': 'true',
      'aria-label': 'Services with quota',
      className: 'flex max-h-full w-full flex-col gap-2 overflow-y-auto rounded-xl border p-3 shadow-xl',
      style: { background: 'var(--ui-bg-elevated)', borderColor: 'var(--ui-stroke-secondary)' },
      children: [
        jsxs('div', { className: 'flex items-start justify-between gap-2', children: [
          jsxs('div', { children: [
            jsx('div', { className: 'text-xs font-semibold', children: 'Services with quota' }),
            jsx('div', { className: 'mt-0.5 text-[0.625rem] leading-relaxed', style: { color: 'var(--ui-text-tertiary)' }, children: 'Only checked services are queried and shown.' })
          ] }),
          jsx('button', {
            type: 'button',
            title: 'Close',
            'aria-label': 'Close settings',
            onClick: onClose,
            className: 'inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md hover:text-(--ui-accent)',
            style: { color: 'var(--ui-text-tertiary)' },
            children: jsx(icons.X, { size: 12 })
          })
        ] }),
        rows.length === 0
          ? jsx(Empty, { children: 'No providers reported yet. Refresh first.' })
          : jsxs('div', { className: 'flex flex-col', children: rows.map(row => jsxs('label', {
              key: row.id,
              className: 'flex cursor-pointer items-start gap-2 border-b py-1.5 last:border-b-0',
              style: { borderColor: 'var(--ui-stroke-secondary)' },
              children: [
                jsx('input', {
                  type: 'checkbox',
                  className: 'mt-0.5',
                  checked: selected[row.id] !== false,
                  onChange: event => toggle(row.id, event.target.checked)
                }),
                jsxs('span', { className: 'min-w-0 flex-1', children: [
                  jsx('span', { className: 'block truncate text-[0.6875rem]', children: row.label || row.id }),
                  jsx('span', {
                    className: 'block truncate text-[0.5625rem]',
                    style: { color: 'var(--ui-text-tertiary)' },
                    title: providerHint(row),
                    children: providerHint(row)
                  })
                ] })
              ]
            })) }),
        jsxs('div', { className: 'flex items-center justify-end gap-2 pt-1', children: [
          jsx('button', {
            type: 'button',
            onClick: onClose,
            className: 'rounded px-2 py-1 text-[0.6875rem]',
            style: { color: 'var(--ui-text-tertiary)', border: '1px solid var(--ui-stroke-secondary)' },
            children: 'Cancel'
          }),
          jsx('button', {
            type: 'button',
            disabled: busy,
            onClick: () => onSave(hidden, shown),
            className: 'rounded px-2.5 py-1 text-[0.6875rem] font-semibold disabled:opacity-50',
            style: { background: 'var(--ui-accent)', color: 'var(--ui-text-primary)' },
            children: busy ? 'Saving…' : 'Save'
          })
        ] })
      ]
    })
  })
}

// -- pestaña: Análisis --------------------------------------------------------

function Stat({ label, value }) {
  return jsxs('div', { className: 'flex-1 rounded-lg border px-2 py-2', style: { borderColor: 'var(--ui-stroke-secondary)' }, children: [
    jsx('div', { className: 'text-[0.625rem]', style: { color: 'var(--ui-text-tertiary)' }, children: label }),
    jsx('div', { className: 'mt-0.5 text-xs font-semibold tabular-nums', children: fmt(value) })
  ] })
}

function DailyChart({ daily }) {
  const rows = Array.isArray(daily) ? daily : []
  if (rows.length === 0) return jsx(Empty, { children: 'No daily data for the selected range.' })
  const max = Math.max(...rows.map(r => num(r.tokens)), 1)
  return jsxs('div', {
    className: 'flex h-24 items-end gap-1',
    children: rows.map((r, i) => jsx('div', {
      key: r.date || i,
      className: 'flex min-w-0 flex-1 flex-col items-center justify-end gap-1',
      title: `${r.date}: ${fmt(r.tokens)} tokens`,
      children: [
        jsxs('div', {
          className: 'w-full rounded-t-sm',
          style: { height: `${Math.max(3, (num(r.tokens) / max) * 100)}%`, background: 'var(--ui-accent)' }
        }),
        jsx('span', {
          className: 'w-full truncate text-center text-[0.5rem]',
          style: { color: 'var(--ui-text-tertiary)' },
          children: String(r.date || '').slice(5)
        })
      ]
    }))
  })
}

function AnalyticsTab({ data, range, onRange }) {
  const a = data.analytics || EMPTY.analytics
  const projects = Array.isArray(a.projects) ? a.projects : []
  const shownRange = a.range || range
  return jsxs('div', { className: 'flex flex-col gap-3', children: [
    jsxs(SectionTitle, { right: jsx(RangePicker, { value: range, onChange: onRange }), children: `Analytics · ${shownRange}` }),
    jsxs('div', { className: 'flex gap-1.5', children: [
      jsx(Stat, { label: 'Tokens', value: a.totalTokens }),
      jsx(Stat, { label: 'Cache', value: a.cacheRead })
    ] }),
    jsxs('div', { className: 'flex gap-1.5', children: [
      jsx(Stat, { label: 'Input', value: a.input }),
      jsx(Stat, { label: 'Reasoning', value: a.reasoning }),
      jsx(Stat, { label: 'Output', value: a.output })
    ] }),
    jsx('div', {
      className: 'rounded-lg border p-2.5',
      style: { borderColor: 'var(--ui-stroke-secondary)' },
      children: jsx(DailyChart, { daily: a.daily })
    }),
    jsx(SectionTitle, { children: 'Projects' }),
    projects.length === 0
      ? jsx(Empty, { children: 'No projects with activity in this range.' })
      : projects.map(p => jsxs('div', {
          key: p.id || p.label,
          className: 'flex items-center justify-between gap-2 border-b py-1.5 text-[0.6875rem] last:border-b-0',
          style: { borderColor: 'var(--ui-stroke-secondary)' },
          children: [
            jsxs('span', { className: 'min-w-0 truncate', children: [
              p.label || p.id || 'Project',
              p.sessions ? jsx('span', { style: { color: 'var(--ui-text-tertiary)' }, children: ` · ${p.sessions} sessions` }) : null
            ] }),
            jsx('span', { className: 'shrink-0 tabular-nums', style: { color: 'var(--ui-text-secondary)' }, children: fmt(p.tokens) })
          ]
        }))
  ] })
}

// -- pestaña: Modelos ---------------------------------------------------------

function ModelsTab({ data, range, onRange }) {
  const models = Array.isArray(data.models) ? data.models : []
  return jsxs('div', { className: 'flex flex-col gap-3', children: [
    jsxs(SectionTitle, { right: jsx(RangePicker, { value: range, onChange: onRange }), children: 'Models' }),
    models.length === 0
      ? jsx(Empty, { children: 'No model usage recorded for this range.' })
      : jsxs('div', {
          className: 'overflow-hidden rounded-lg border',
          style: { borderColor: 'var(--ui-stroke-secondary)' },
          children: [
            jsxs('div', {
              className: 'grid grid-cols-[1fr_3.2rem] gap-2 px-2 py-1.5 text-[0.5625rem] font-semibold uppercase tracking-wide',
              style: { color: 'var(--ui-text-tertiary)', borderBottom: '1px solid var(--ui-stroke-secondary)' },
              children: [jsx('span', { children: 'Provider / model' }), jsx('span', { className: 'text-right', children: 'Tokens' })]
            }),
            models.map((m, i) => jsxs('div', {
              key: `${m.provider || ''}:${m.model || ''}:${i}`,
              className: 'grid grid-cols-[1fr_3.2rem] gap-2 px-2 py-1.5 text-[0.6875rem]',
              style: i % 2 ? { background: 'var(--ui-stroke-secondary)' } : undefined,
              children: [
                jsxs('div', { className: 'min-w-0', children: [
                  jsx('div', { className: 'truncate', children: m.model || 'Model' }),
                  jsx('div', { className: 'truncate text-[0.5625rem]', style: { color: 'var(--ui-text-tertiary)' }, children: m.provider || '' })
                ] }),
                jsx('div', {
                  className: 'text-right tabular-nums',
                  title: `input ${fmt(m.input)} · output ${fmt(m.output)} · cache ${fmt(m.cacheRead)} · reasoning ${fmt(m.reasoning)}`,
                  children: fmt(m.tokens)
                })
              ]
            }))
          ]
        })
  ] })
}

// -- pestaña: Info ------------------------------------------------------------

function InfoRow({ label, value }) {
  return jsxs('div', {
    className: 'flex items-start justify-between gap-3 py-1.5 text-[0.6875rem]',
    style: { borderBottom: '1px solid var(--ui-stroke-secondary)' },
    children: [
      jsx('span', { className: 'shrink-0', style: { color: 'var(--ui-text-tertiary)' }, children: label }),
      jsx('span', { className: 'min-w-0 break-words text-right', children: value === undefined || value === null || value === '' ? '—' : String(value) })
    ]
  })
}

function AboutTab({ data, gateway }) {
  const notes = Array.isArray(data.notes) ? data.notes : []
  const providers = Array.isArray(data.providers) ? data.providers : []
  const sourceLabel = { opencode: 'OpenCode', hermes: 'Hermes', mixed: 'Mixed' }[data.source] || String(data.source || '—')
  return jsxs('div', { className: 'flex flex-col gap-3', children: [
    jsxs('div', { children: [
      jsx(SectionTitle, { children: 'Data source' }),
      jsx(InfoRow, { label: 'Source', value: sourceLabel }),
      jsx(InfoRow, { label: 'OpenCode connected', value: data.opencode?.connected ? 'yes' : 'no' }),
      jsx(InfoRow, { label: 'OpenCode version', value: data.opencode?.version }),
      jsx(InfoRow, { label: 'OpenCode error', value: data.opencode?.error }),
      jsx(InfoRow, { label: 'Hermes gateway', value: gateway || '—' }),
      jsx(InfoRow, { label: 'Updated', value: data.generatedAt ? clock(data.generatedAt) : '—' })
    ] }),
    providers.length > 0
      ? jsxs('div', { children: [
          jsx(SectionTitle, { children: 'Services' }),
          providers.map(row => jsx(InfoRow, {
            key: row.id,
            label: row.label || row.id,
            value: `${row.enabled === false ? 'hidden' : 'on'} · ${providerHint(row)}`
          }))
        ] })
      : null,
    notes.length > 0
      ? jsxs('div', { children: [
          jsx(SectionTitle, { children: 'Backend notes' }),
          jsxs('ul', { className: 'flex flex-col gap-1 text-[0.6875rem] leading-relaxed', style: { color: 'var(--ui-text-secondary)' },
            children: notes.map((note, i) => jsx('li', { key: i, children: `• ${note}` })) })
        ] })
      : null,
    jsx('p', {
      className: 'text-[0.625rem] leading-relaxed',
      style: { color: 'var(--ui-text-tertiary)' },
      children: 'Local pane: a port of the opencode-quota-gui UI inside Hermes Desktop. No external services and no data sent to the cloud.'
    })
  ] })
}

// -- panel principal ----------------------------------------------------------

function QuotaPane({ ctx }) {
  const [tab, setTab] = useState('quota')
  const [range, setRange] = useState('7d')
  const [pctMode, setPctMode] = useState('used')
  const [now, setNow] = useState(() => Date.now())
  const [busy, setBusy] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const qc = useQueryClient()
  const gateway = useValue(host.state.gateway)

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), POLL_MS)
    return () => clearInterval(timer)
  }, [])

  const snap = useQuery({
    queryKey: [ID, 'snapshot', range],
    queryFn: () => ctx.rest(`/snapshot?range=${encodeURIComponent(range)}`),
    refetchInterval: POLL_MS,
    staleTime: 15000,
    retry: 1,
    refetchOnWindowFocus: false
  })
  const services = useQuery({
    queryKey: [ID, 'providers'],
    queryFn: () => ctx.rest('/providers'),
    enabled: settingsOpen,
    staleTime: 15000,
    retry: 1,
    refetchOnWindowFocus: false
  })
  const data = snap.data || EMPTY
  const generatedAt = data.generatedAt ? clock(data.generatedAt) : '—'
  const providerRows = Array.isArray(services.data?.providers) && services.data.providers.length
    ? services.data.providers
    : (Array.isArray(data.providers) ? data.providers : [])

  const refresh = async () => {
    if (busy) return
    setBusy(true)
    try {
      await ctx.rest('/refresh', { method: 'POST' })
      await qc.invalidateQueries({ queryKey: [ID, 'snapshot'] })
      haptic('tap')
    } catch (error) {
      if (typeof host.notifyError === 'function') {
        host.notifyError(error, 'Could not refresh quota')
      } else {
        host.notify({ kind: 'error', message: `Could not refresh quota: ${error?.message || error}` })
      }
    } finally {
      setBusy(false)
    }
  }

  const savePrefs = async (hidden, shown) => {
    setBusy(true)
    try {
      await ctx.rest('/prefs', { method: 'POST', body: { hidden, shown } })
      await qc.invalidateQueries({ queryKey: [ID] })
      haptic('tap')
      setSettingsOpen(false)
    } catch (error) {
      if (typeof host.notifyError === 'function') {
        host.notifyError(error, 'Could not save the services selection')
      } else {
        host.notify({ kind: 'error', message: `Could not save the services selection: ${error?.message || error}` })
      }
    } finally {
      setBusy(false)
    }
  }

  return jsxs('div', { className: 'relative h-full', children: [
    jsxs('div', { className: 'flex h-full flex-col gap-3 overflow-y-auto p-3 text-sm', children: [
    jsxs('div', { className: 'flex items-center justify-between gap-2', children: [
      jsx('div', { className: 'inline-flex flex-wrap gap-0.5 rounded-md p-0.5', style: { background: 'var(--ui-stroke-secondary)' },
        children: TABS.map(t => jsx('button', {
          key: t.id,
          type: 'button',
          onClick: () => setTab(t.id),
          className: cn(
            'rounded px-2 py-1 text-[0.6875rem] transition-colors',
            tab === t.id ? 'font-semibold' : 'text-(--ui-text-tertiary) hover:text-(--ui-text-secondary)'
          ),
          style: tab === t.id ? { background: 'var(--ui-accent)', color: 'var(--ui-text-primary)' } : undefined,
          children: t.label
        }))
      }),
      jsxs('div', { className: 'flex shrink-0 items-center gap-0.5', children: [
        jsx('button', {
          type: 'button',
          title: 'Choose the services you have',
          'aria-label': 'Choose the services you have',
          onClick: () => {
            haptic('tap')
            setSettingsOpen(true)
          },
          className: 'inline-flex h-7 w-7 items-center justify-center rounded-md transition-colors hover:text-(--ui-accent)',
          style: { color: 'var(--ui-text-tertiary)' },
          children: jsx(icons.Settings, { size: 13 })
        }),
        jsx('button', {
          type: 'button',
          title: 'Refresh now',
          'aria-label': 'Refresh now',
          disabled: busy || Boolean(snap.isFetching),
          onClick: refresh,
          className: 'inline-flex h-7 w-7 items-center justify-center rounded-md transition-colors hover:text-(--ui-accent) disabled:opacity-50',
          style: { color: 'var(--ui-text-tertiary)' },
          children: jsx(icons.RefreshCw, { size: 13, className: busy || snap.isFetching ? 'animate-spin' : undefined })
        })
      ] })
    ] }),
    jsxs('div', {
      className: 'flex items-center justify-between gap-2 text-[0.625rem]',
      style: { color: 'var(--ui-text-tertiary)' },
      children: [
        jsx('span', { children: snap.isFetching ? 'Refreshing…' : `Updated ${generatedAt}` }),
        jsx('span', { children: `Source: ${data.source || '—'}` })
      ]
    }),
    snap.isError
      ? jsxs('div', { className: 'flex flex-col items-start gap-2 rounded-lg border p-3 text-xs', style: { borderColor: 'var(--ui-stroke-secondary)' }, children: [
          jsx('div', { style: { color: 'var(--ui-text-secondary)' }, children: `Could not read snapshot: ${snap.error?.message || snap.error || 'unknown error'}` }),
          jsx('button', {
            type: 'button',
            onClick: () => snap.refetch(),
            className: 'rounded px-2 py-1 text-[0.6875rem]',
            style: { color: 'var(--ui-accent)', border: '1px solid var(--ui-stroke-secondary)' },
            children: 'Retry'
          })
        ] })
      : snap.isLoading
        ? jsx('div', { className: 'py-6 text-center text-xs', style: { color: 'var(--ui-text-tertiary)' }, children: 'Loading quota and usage…' })
        : tab === 'quota'
          ? jsx(QuotaTab, { data, now, mode: pctMode, onMode: setPctMode })
          : tab === 'analytics'
            ? jsx(AnalyticsTab, { data, range, onRange: setRange })
            : tab === 'models'
              ? jsx(ModelsTab, { data, range, onRange: setRange })
              : jsx(AboutTab, { data, gateway })
    ] }),
    settingsOpen
      ? jsx(SettingsModal, {
          rows: providerRows,
          busy,
          onClose: () => setSettingsOpen(false),
          onSave: savePrefs
        })
      : null
  ] })
}

// -- pane toggle --------------------------------------------------------------
// The SDK can reveal a pane and report whether it is visible, but has no call to
// hide one. The pane is registered hideOnly (so the host never offers "Close",
// which for a single-pane plugin turns the whole plugin off), and the chip hides
// it by pressing the zone's own Minimize control, the same button the user would
// click, so the host's layout logic runs as usual.

const PANE_ID = `${ID}:pane`

function paneIsVisible() {
  try {
    const store = typeof host.paneVisibility === 'function' ? host.paneVisibility(PANE_ID) : null
    if (store && typeof store.get === 'function') return !!store.get()
  } catch { /* older host: fall through to the DOM */ }
  const tab = document.querySelector(`[data-pane-tab-id="${PANE_ID}"]`)
  return !!(tab && tab.offsetParent !== null)
}

function hidePane() {
  const tab = document.querySelector(`[data-pane-tab-id="${PANE_ID}"]`)
  // Walk up from the tab to the zone that owns the strip and find its Minimize.
  for (let el = tab?.parentElement, depth = 0; el && depth < 6; el = el.parentElement, depth++) {
    const minimize = [...el.querySelectorAll('button,[role="button"]')]
      .find(b => /^(minimize|hide)$/i.test(b.getAttribute('aria-label') || ''))
    if (minimize) {
      minimize.click()
      return true
    }
  }
  return false
}

function togglePane() {
  if (paneIsVisible() && hidePane()) return
  if (typeof host.revealPane === 'function') host.revealPane(PANE_ID)
}

// -- chip de la barra de estado ----------------------------------------------

function QuotaChip({ ctx }) {
  const snap = useQuery({
    queryKey: [ID, 'snapshot', '7d'],
    queryFn: () => ctx.rest('/snapshot?range=7d'),
    refetchInterval: POLL_MS,
    staleTime: 15000,
    retry: 1,
    refetchOnWindowFocus: false
  })
  const data = snap.data || EMPTY
  const cards = Array.isArray(data.quota?.cards) ? data.quota.cards : []
  const [pin] = usePin()
  const pinned = pin ? pinnable(cards).find(o => o.key === pin) || null : null
  const values = cards.flatMap(c => Array.isArray(c.windows) ? c.windows.map(pctUsed) : []).filter(v => v !== null)
  const top = values.length ? Math.max(...values) : null
  const balance = cards
    .flatMap(c => (Array.isArray(c.windows) ? c.windows : []).filter(isBalanceWindow))
    .find(window => num(window.remaining) > 0) || null
  const pinnedPct = pinned ? pctUsed(pinned.window) : null
  const label = pinnedPct !== null
    ? `Usage ${Math.round(pinnedPct)}%`
    : top !== null
      ? `Usage ${Math.round(top)}%`
      : balance ? money(balance.remaining, balance.unit) : 'Usage —'
  const tip = pinnedPct !== null
    ? `${pinned.label}: ${Math.round(pinnedPct)}% used (pinned). Click to open or close Quota & Usage.`
    : top === null
      ? (balance
          ? `${balance.label || 'Balance'}: ${money(balance.remaining, balance.unit)} · ${cards.length} provider(s). Click to open or close Quota & Usage.`
          : `No quota data (source: ${data.source || '—'}). Click to open or close Quota & Usage.`)
      : `Highest use: ${Math.round(top)}% · ${cards.length} provider(s). Pick a window under Status bar in the pane. Click to open or close Quota & Usage.`

  return jsx(Tip, { label: tip, children: jsx('button', {
    type: 'button',
    className: cn(
      'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] transition-colors',
      'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-(--ui-text-secondary)'
    ),
    onClick: () => {
      haptic('tap')
      togglePane()
    },
    children: label
  }) })
}

export default {
  id: ID,
  name: 'Quota & Usage',
  register(ctx) {
    ctx.register({
      id: 'pane',
      area: 'panes',
      title: 'Quota & Usage',
      data: { placement: 'right', width: '360px', collapsible: true, hideOnly: true },
      render: () => jsx(QuotaPane, { ctx })
    })
    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 130,
      render: () => jsx(QuotaChip, { ctx })
    })
  }
}
