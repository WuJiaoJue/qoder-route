import { motion, AnimatePresence } from 'framer-motion'
import { useState, useEffect } from 'react'
import { usePoolStatus, useAddAccount, useDeleteAccount, useRefreshQuota, useUpdateAccount, fetchAccountPat, useSettings, useAvailableAccounts, useExhaustedAccounts } from '../../hooks/useApi'
import { StatusBadge, Card, Modal, Skeleton, EmptyState } from '../ui/GlassPanel'
import { timeAgo, planEndInfo } from '../../lib/utils'
import { Plus, Trash2, KeyRound, Activity, ArrowUpRight, RefreshCw, Crown, Copy, Check, Wallet, WalletMinimal, CalendarClock, ScrollText, Pause, Play } from 'lucide-react'
import { Link } from 'react-router-dom'
import type { Account } from '../../types'

const stagger = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.05 } },
}
const rise = {
  hidden: { opacity: 0, y: 14 },
  show: { opacity: 1, y: 0, transition: { duration: 0.35, ease: [0.22, 1, 0.36, 1] } },
}

function getStatus(acc: Account): 'active' | 'error' | 'disabled' {
  // Operator intent outranks health: a disabled account is inert regardless of
  // its quota/failure state, so it reads as "Disabled" rather than "Error".
  if (!acc.enabled) return 'disabled'
  if (acc.consecutive_failures >= 3) return 'error'
  if (acc.last_error_message) return 'error'
  // `is_quota_exceeded` covers the PLAN quota only — upstream sets it from
  // userQuota alone, while its own exhausted check sums that with the org pool
  // and top-ups (qodercli's IMe). So the flag alone does not mean "empty":
  // jue wu and qoder 2 both carry the flag with 500 shared credits standing and
  // the backend routes them. Mirror the backend rather than the raw flag, or
  // the panel advertises Error on accounts that are serving requests.
  const spendable = acc.spendable_total ?? acc.quota_remaining ?? 0
  const hasDedicated = acc.dedicated_resource_remaining != null && acc.dedicated_resource_remaining > 0
  if (acc.is_quota_exceeded && spendable <= 0 && !hasDedicated) return 'error'
  return 'active'
}

/* ── Plan expiry chip: end date + days left, color-coded by urgency ── */
function PlanEndChip({ epoch }: { epoch: number | null }) {
  const info = planEndInfo(epoch)
  if (!info) return null

  const expired = info.daysLeft <= 0
  const tone = expired
    ? 'text-red-400'
    : info.daysLeft <= 2
      ? 'text-red-400'
      : info.daysLeft <= 7
        ? 'text-amber-400'
        : 'text-neutral-500'

  return (
    <span className={`chip chip-muted ml-1 ${tone}`} title={`Plan ends ${info.label}`}>
      <CalendarClock size={9} />
      {expired ? `expired ${info.label}` : `${info.label} · ${info.daysLeft}d left`}
    </span>
  )
}

/* ── Credit balances: every pool rendered the same way ── */
function QuotaBar({ acc }: { acc: Account }) {
  if (acc.quota_total == null && acc.dedicated_resource_remaining == null && acc.org_resource_remaining == null) {
    return (
      <div className="flex items-center gap-2 text-[11px] text-neutral-600">
        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
          <path d="M12 20a8 8 0 1 1 8-8" /><path d="M12 12l4-4" />
        </svg>
        <span>quota not fetched</span>
      </div>
    )
  }

  // Every pool is one row of the same shape: a used and a total, or just a
  // remaining when the total is not reported. The plan quota is not special
  // ("used/left" above a bar plus a list below) — that split is what made the
  // same credits appear twice (3000 used · 500 left, then 组织资源包 500/500
  // repeating the 500) and made the pools impossible to compare.
  type Pool = { label: string; used: number | null; total: number | null; remaining: number | null; note: string | null }
  const pools: Pool[] = []

  if (acc.quota_total != null) {
    const total = acc.quota_total
    const used = acc.quota_used ?? (acc.quota_remaining != null ? total - acc.quota_remaining : 0)
    pools.push({
      label: acc.plan_name ? `套餐 · ${acc.plan_name}` : '套餐',
      used,
      total,
      remaining: acc.quota_remaining ?? total - used,
      note: null,
    })
  }
  if (acc.org_resource_remaining != null && (acc.org_resource_cap ?? 0) > 0) {
    pools.push({
      label: '组织资源包',
      used: null,
      total: acc.org_resource_cap ?? null,
      remaining: acc.org_resource_remaining,
      note: '全组织共享',
    })
  }
  if (acc.add_on_remaining != null && (acc.add_on_total ?? 0) > 0) {
    pools.push({
      label: '加购额度',
      used: null,
      total: acc.add_on_total ?? null,
      remaining: acc.add_on_remaining,
      note: null,
    })
  }
  if (acc.dedicated_resource_remaining != null) {
    pools.push({
      label: acc.dedicated_resource_name || '专属积分',
      used: null,
      total: acc.dedicated_resource_total ?? null,
      remaining: acc.dedicated_resource_remaining,
      note: acc.dedicated_resource_expires_at
        ? `exp ${new Date(acc.dedicated_resource_expires_at * 1000).toLocaleDateString()}`
        : null,
    })
  }

  // One number answers "can this account serve a request": the sum upstream
  // itself uses for its exhausted check, plus the per-surface package, which is
  // the same allowance the backend grants it.
  const spendable = acc.spendable_total ?? 0
  const dedicated = acc.dedicated_resource_remaining ?? 0
  const exhausted = spendable <= 0 && dedicated <= 0

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between text-[11px]">
        <span className="flex items-center gap-1.5 text-neutral-500">
          Credits
          {acc.plan_name && (
            <span className="chip chip-muted ml-1">
              <Crown size={9} />
              {acc.plan_name}
            </span>
          )}
          <PlanEndChip epoch={acc.plan_end_date} />
        </span>
        <span className={`tabular-nums ${exhausted ? 'text-white font-semibold' : ''}`}>
          {exhausted ? (
            <span>exhausted</span>
          ) : (
            <>
              <span className="text-neutral-100 font-semibold">{Math.round(spendable + dedicated)}</span> left
            </>
          )}
        </span>
      </div>
      <div className="space-y-1.5">
        {pools.map((pool) => {
          const done = pool.remaining != null && pool.remaining <= 0
          // A bar per pool, each against its OWN total. Drawn as "used", the
          // same direction as the pool credits bar above, so the page has one
          // reading: fuller means more spent.
          const denom = pool.total != null && pool.total > 0 ? pool.total : null
          const usedPct =
            denom != null && pool.remaining != null
              ? Math.min(Math.max((denom - pool.remaining) / denom, 0), 1)
              : 0
          return (
            <div key={pool.label}>
              <div className="flex items-center justify-between text-[10px]">
                <span className="flex min-w-0 items-center gap-1 text-neutral-500">
                  <span className="truncate" title={pool.label}>{pool.label}</span>
                  {pool.note && <span className="shrink-0 text-neutral-600">· {pool.note}</span>}
                </span>
                <span className={`shrink-0 tabular-nums ${done ? 'text-neutral-600' : 'text-neutral-300'}`}>
                  {pool.remaining != null && pool.total != null
                    ? `${Math.round(pool.remaining)} / ${Math.round(pool.total)}`
                    : pool.remaining != null
                      ? `${Math.round(pool.remaining)} left`
                      : '—'}
                </span>
              </div>
              {denom != null && (
                <div
                  className="mt-1 h-[3px] rounded-full overflow-hidden"
                  style={{ background: 'rgba(255,255,255,0.07)' }}
                >
                  <div
                    className="h-full rounded-full transition-[width] duration-700 ease-out"
                    style={{ width: `${usedPct * 100}%`, background: done ? 'rgba(255,255,255,0.12)' : '#e5e5e5' }}
                  />
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

/* ── Copy full PAT to clipboard ── */
function CopyPatButton({ accountId }: { accountId: number }) {
  const [copied, setCopied] = useState(false)

  const onCopy = async () => {
    try {
      const pat = await fetchAccountPat(accountId)
      await navigator.clipboard.writeText(pat)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      /* clipboard or fetch failed — leave icon unchanged */
    }
  }

  return (
    <button onClick={onCopy} className="icon-btn w-5 h-5 shrink-0" title="Copy full PAT">
      {copied ? <Check size={11} className="text-white" /> : <Copy size={11} />}
    </button>
  )
}

function AccountCard({ acc, onDelete, onRefreshQuota, onToggleEnabled, onPriorityChange, onReserveChange, quotaRefreshing, quotaRefreshed, showEmail, showTokens, showRequests }: {
  acc: Account
  onDelete: () => void
  onRefreshQuota: () => void
  onToggleEnabled: () => void
  onPriorityChange: (priority: number) => void
  onReserveChange: (reserve: number) => void
  quotaRefreshing: boolean
  quotaRefreshed: boolean
  showEmail: boolean
  showTokens: boolean
  showRequests: boolean
}) {
  const status = getStatus(acc)
  // Priority is edited inline; keep a local draft so typing doesn't fire a
  // PATCH per keystroke (the request goes out on blur / Enter).
  const [priorityDraft, setPriorityDraft] = useState(String(acc.priority))
  useEffect(() => { setPriorityDraft(String(acc.priority)) }, [acc.priority])

  const commitPriority = () => {
    const parsed = parseInt(priorityDraft, 10)
    if (Number.isNaN(parsed) || parsed === acc.priority) {
      setPriorityDraft(String(acc.priority))
      return
    }
    onPriorityChange(parsed)
  }

  // Reserve uses the same draft-then-commit pattern as priority.
  const [reserveDraft, setReserveDraft] = useState(String(acc.reserve_credits ?? 0))
  useEffect(() => { setReserveDraft(String(acc.reserve_credits ?? 0)) }, [acc.reserve_credits])

  const commitReserve = () => {
    const parsed = parseInt(reserveDraft, 10)
    if (Number.isNaN(parsed) || parsed < 0 || parsed > 2000) {
      setReserveDraft(String(acc.reserve_credits ?? 0))
      return
    }
    if (parsed === (acc.reserve_credits ?? 0)) return
    onReserveChange(parsed)
  }

  return (
    <motion.div variants={rise} layout>
      {/* Disabled accounts stay visible (so they can be re-enabled) but read as
          inert: dimmed, with the toggle as the obvious next action. */}
      <Card className={`p-5 group transition-opacity ${acc.enabled ? '' : 'opacity-55'}`}>
        <div className="flex items-start justify-between gap-4">
          <div className="flex items-center gap-3 min-w-0">
            <div
              className="w-9 h-9 rounded-lg flex items-center justify-center shrink-0 text-[13px] font-bold"
              style={{
                background: 'rgba(255,255,255,0.06)',
                border: '1px solid rgba(255,255,255,0.1)',
                color: '#e5e5e5',
              }}
            >
              {acc.name.slice(0, 2).toUpperCase()}
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2.5">
                <span className="font-semibold text-white truncate tracking-tight">{acc.name}</span>
                <StatusBadge status={status} />
              </div>
              {showEmail && acc.email && (
                <div className="text-[10px] text-neutral-600 truncate mt-0.5">{acc.email}</div>
              )}
              <div className="flex items-center gap-1.5 mt-1 text-[11px] text-neutral-500 font-mono">
                <KeyRound size={10} className="shrink-0" />
                <span className="truncate">{acc.pat_short}</span>
                <CopyPatButton accountId={acc.id} />
              </div>
            </div>
          </div>

          <div
            className={`flex items-center gap-1 transition-opacity duration-200 ${
              quotaRefreshing || quotaRefreshed
                ? 'opacity-100'
                : 'opacity-0 group-hover:opacity-100'
            }`}
          >
            <Link to={`/logs?account=${acc.id}`} className="icon-btn" title="View logs">
              <ScrollText size={14} />
            </Link>
            <button
              onClick={onToggleEnabled}
              className="icon-btn"
              title={acc.enabled ? 'Disable (remove from rotation)' : 'Enable (return to rotation)'}
            >
              {acc.enabled ? <Pause size={14} /> : <Play size={14} className="text-white" />}
            </button>
            <button
              onClick={onRefreshQuota}
              disabled={quotaRefreshing}
              className="icon-btn"
              title={quotaRefreshed ? 'Quota refreshed' : 'Refresh quota'}
            >
              {quotaRefreshed ? (
                <Check size={14} className="text-white" />
              ) : (
                <RefreshCw size={14} className={quotaRefreshing ? 'animate-spin' : ''} />
              )}
            </button>
            <button onClick={onDelete} className="icon-btn" title="Remove">
              <Trash2 size={14} />
            </button>
          </div>
        </div>

        {/* Priority: higher wins in rotation. Always visible (not hover-only)
            because the current value is operationally meaningful. */}
        <div className="mt-3 flex items-center gap-2 text-[11px] text-neutral-500">
          <span className="uppercase tracking-wider text-[10px] text-neutral-600">Priority</span>
          <input
            type="number"
            min={-100}
            max={100}
            value={priorityDraft}
            onChange={(e) => setPriorityDraft(e.target.value)}
            onBlur={commitPriority}
            onKeyDown={(e) => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur() }}
            className="w-16 rounded-md px-2 py-0.5 text-[11px] tabular-nums text-neutral-200 outline-none focus:ring-1 focus:ring-neutral-500"
            style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.1)' }}
            title="Higher priority is preferred in rotation (-100..100)"
          />
          <span className="text-[10px] text-neutral-600">higher is preferred</span>
        </div>

        {/* Per-account credit reserve: stop spending this account before it is
            drained. Paid models only — free models ignore it. */}
        <div className="mt-2 flex items-center gap-2 text-[11px] text-neutral-500">
          <span className="uppercase tracking-wider text-[10px] text-neutral-600">Reserve</span>
          <input
            type="number"
            min={0}
            max={2000}
            value={reserveDraft}
            onChange={(e) => setReserveDraft(e.target.value)}
            onBlur={commitReserve}
            onKeyDown={(e) => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur() }}
            className="w-16 rounded-md px-2 py-0.5 text-[11px] tabular-nums text-neutral-200 outline-none focus:ring-1 focus:ring-neutral-500"
            style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.1)' }}
            title="Credits kept in hand on this account (0 = off, max 2000)"
          />
          <span className="text-[10px] text-neutral-600">credits kept in hand</span>
        </div>

        <div className="mt-4">
          <QuotaBar acc={acc} />
        </div>
        <div
          className="mt-3 pt-3 flex items-center gap-5 text-[11px] text-neutral-500"
          style={{ borderTop: '1px solid rgba(255,255,255,0.06)' }}
        >
          {showRequests && (
            <span className="flex items-center gap-1.5">
              <Activity size={11} className="text-neutral-600" />
              <span className="tabular-nums">{acc.total_requests.toLocaleString()}</span> req
            </span>
          )}
          {showTokens && (
            <span className="flex items-center gap-1.5">
              <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className="text-neutral-600">
                <path d="M4 17l6-6-6-6M12 19h8" />
              </svg>
              <span className="tabular-nums">{acc.total_tokens.toLocaleString()}</span> tok
            </span>
          )}
          <span className="ml-auto text-neutral-600">
            {acc.last_used_at ? timeAgo(acc.last_used_at) : 'never used'}
          </span>
        </div>

        {acc.last_error_message && (
          <div
            className="mt-3 px-3 py-2 rounded-lg text-[11px] font-mono text-neutral-300 line-clamp-1"
            style={{ background: 'rgba(255,255,255,0.04)', border: '1px solid rgba(255,255,255,0.1)' }}
          >
            {acc.last_error_message}
          </div>
        )}
      </Card>
    </motion.div>
  )
}

export function AccountManager() {
  const { data: pool, error } = usePoolStatus()
  const { data: appSettings } = useSettings()
  const addAccount = useAddAccount()
  const deleteAccount = useDeleteAccount()
  const refreshQuota = useRefreshQuota()
  const updateAccount = useUpdateAccount()
  
  // Use dedicated endpoints for filtered views
  const { data: availableData, isLoading: loadingAvailable } = useAvailableAccounts()
  const { data: exhaustedData, isLoading: loadingExhausted } = useExhaustedAccounts()

  const [showAdd, setShowAdd] = useState(false)
  const [addForm, setAddForm] = useState({ name: '', pat_token: '', priority: 0 })
  const [quotaRefreshingId, setQuotaRefreshingId] = useState<number | null>(null)
  const [quotaRefreshedId, setQuotaRefreshedId] = useState<number | null>(null)
  const [pendingDelete, setPendingDelete] = useState<Account | null>(null)

  const [activeTab, setActiveTab] = useState<'available' | 'exhausted'>('available')

  // Get current data based on active tab.
  //
  // The Available tab also shows disabled accounts (dimmed, with a Disabled
  // badge) even though `/available` excludes them from routing: a disabled row
  // matches neither tab's filter, and hiding it would leave no way to
  // re-enable it. The tab's count still reflects the routing-accurate number,
  // so the badge stays honest while the list stays actionable.
  const disabledAccounts = (pool?.accounts ?? []).filter((a) => !a.enabled)
  const currentAccounts = activeTab === 'available'
    ? [...(availableData?.accounts ?? []), ...disabledAccounts]
    : (exhaustedData?.accounts ?? [])

  const handleAdd = async () => {
    try {
      const trimmedName = addForm.name.trim()
      await addAccount.mutateAsync({
        ...(trimmedName ? { name: trimmedName } : {}),
        pat_token: addForm.pat_token,
        priority: addForm.priority,
        model_level: 'auto',
      })
      setShowAdd(false)
      setAddForm({ name: '', pat_token: '', priority: 0 })
    } catch {
      /* surfaced via addAccount.isError */
    }
  }

  const handleRefreshQuota = async (id: number) => {
    setQuotaRefreshingId(id)
    setQuotaRefreshedId((cur) => (cur === id ? null : cur))
    try {
      await refreshQuota.mutateAsync(id)
      setQuotaRefreshedId(id)
      window.setTimeout(() => {
        setQuotaRefreshedId((cur) => (cur === id ? null : cur))
      }, 3000)
    } catch {
      /* mutation error state handles display */
    } finally {
      setQuotaRefreshingId(null)
    }
  }

  const handleConfirmDelete = async () => {
    if (!pendingDelete) return
    try {
      await deleteAccount.mutateAsync(pendingDelete.id)
      setPendingDelete(null)
    } catch {
      /* keep modal open; error surfaces below */
    }
  }

  return (
    <motion.div variants={stagger} initial="hidden" animate="show" className="space-y-6">
      {/* Header */}
      <motion.div variants={rise} className="flex items-center gap-4">
        <div className="flex-1 min-w-0">
          <h1 className="text-[24px] font-bold text-white tracking-tight">Account Pool</h1>
        </div>
        {/* Tabs — centered in header row */}
        {!loadingAvailable && !loadingExhausted && !error && pool?.accounts && pool.accounts.length > 0 && (
          <div className="inline-flex p-1 rounded-xl bg-white/5 border border-white/10 shrink-0">
            <button
              onClick={() => setActiveTab('available')}
              className={`px-4 py-2 rounded-lg text-xs font-medium transition-all duration-300 flex items-center gap-2 ${
                activeTab === 'available'
                  ? 'bg-white text-black shadow-lg'
                  : 'text-neutral-400 hover:text-neutral-300 hover:bg-white/5'
              }`}
            >
              <WalletMinimal size={13} className={activeTab === 'available' ? '' : 'opacity-60'} />
              Available ({availableData?.count ?? 0})
            </button>
            <button
              onClick={() => setActiveTab('exhausted')}
              className={`px-4 py-2 rounded-lg text-xs font-medium transition-all duration-300 flex items-center gap-2 ${
                activeTab === 'exhausted'
                  ? 'bg-white text-black shadow-lg'
                  : 'text-neutral-400 hover:text-neutral-300 hover:bg-white/5'
              }`}
            >
              <Wallet size={13} className={activeTab === 'exhausted' ? '' : 'opacity-60'} />
              Exhausted ({exhaustedData?.count ?? 0})
            </button>
          </div>
        )}
        <div className="flex-1 flex justify-end">
          <button onClick={() => setShowAdd(true)} className="btn-primary">
            <Plus size={15} />
            Add Account
          </button>
        </div>
      </motion.div>

      {/* Stat strip */}
      {pool && (
        <motion.div variants={rise} className="grid grid-cols-4 gap-4">
          {[
            { label: 'Total', value: pool.total_accounts, style: { color: '#fafafa' } },
            { label: 'Active', value: pool.active_accounts, style: { color: '#d4d4d4' } },
            { label: 'Available', value: pool.available_accounts, style: { color: '#a3a3a3' } },
            { label: 'Error', value: pool.accounts_in_cooldown, style: { color: '#737373' } },
          ].map((s) => (
            <Card key={s.label} className="px-5 py-4">
              <div className="text-[10px] font-semibold uppercase tracking-[0.1em] text-neutral-600">{s.label}</div>
              <div className="text-2xl font-bold tabular-nums mt-1" style={s.style}>
                {s.value}
              </div>
            </Card>
          ))}
        </motion.div>
      )}

      {/* Aggregate credits */}
      {pool && (() => {
        const withQuota = pool.accounts.filter((a) => (a.quota_total ?? 0) > 0 || a.dedicated_resource_remaining != null)
        if (!withQuota.length) return null
        // Plan quotas and dedicated packages add up per account. The org pool
        // does not: every member reports the same one balance, so it is
        // collected once per org_id and never summed per account.
        const orgOnce = new Map<string, { remaining: number; cap: number }>()
        for (const a of pool.accounts) {
          if (typeof a.org_resource_remaining !== 'number' || a.org_resource_remaining <= 0) continue
          const key = a.org_id || `solo:${a.id}`
          if (!orgOnce.has(key)) {
            orgOnce.set(key, { remaining: a.org_resource_remaining, cap: a.org_resource_cap ?? 0 })
          }
        }
        const orgTotals = Array.from(orgOnce.values())

        const planTotal = withQuota.reduce((s, a) => s + (a.quota_total ?? 0), 0)
        const planUsed = withQuota.reduce((s, a) => s + (a.quota_used ?? (a.quota_remaining != null ? (a.quota_total ?? 0) - a.quota_remaining : 0)), 0)
        const dedicatedRemaining = withQuota.reduce((s, a) => s + (a.dedicated_resource_remaining ?? 0), 0)
        const dedicatedTotal = withQuota.reduce((s, a) => s + (a.dedicated_resource_total ?? 0), 0)
        const orgRemaining = orgTotals.reduce((s, o) => s + o.remaining, 0)
        const orgCap = orgTotals.reduce((s, o) => s + o.cap, 0)

        // `left` is summed from each pool's own remaining rather than derived
        // from `total - used`: a pool with no reported cap would otherwise make
        // the two disagree.
        const total = planTotal + dedicatedTotal + orgCap
        const left = planTotal - planUsed + dedicatedRemaining + orgRemaining
        const used = total - left
        const pct = total > 0 ? Math.min(Math.max(used / total, 0), 1) : 0
        return (
          <motion.div variants={rise}>
            <Card className="px-5 py-4">
              <div className="flex items-center justify-between">
                <div className="text-[10px] font-semibold uppercase tracking-[0.1em] text-neutral-600">Pool Credits</div>
                <div className="text-[11px] text-neutral-500 tabular-nums">
                  <span className="text-neutral-100 font-semibold">{Math.round(used).toLocaleString()}</span> used
                  <span className="mx-1.5 text-neutral-700">·</span>
                  <span>{Math.round(left).toLocaleString()} left</span>
                  <span className="mx-1.5 text-neutral-700">·</span>
                  <span>{Math.round(total).toLocaleString()} total</span>
                </div>
              </div>
              <div className="mt-3 h-[6px] rounded-full overflow-hidden" style={{ background: 'rgba(255,255,255,0.07)' }}>
                <div
                  className="h-full rounded-full transition-[width] duration-700 ease-out"
                  style={{ width: `${pct * 100}%`, background: '#e5e5e5' }}
                />
              </div>
            </Card>
          </motion.div>
        )
      })()}

      {/* Account cards */}
      {(activeTab === 'available' ? loadingAvailable : loadingExhausted) ? (
        <div className="grid md:grid-cols-2 gap-4">
          {[1, 2].map((i) => <Skeleton key={i} className="h-[150px]" />)}
        </div>
      ) : error ? (
        <Card className="p-6 text-center text-neutral-400 text-sm">{error.message}</Card>
      ) : !pool?.accounts.length ? (
        <Card>
          <EmptyState
            icon={<Plus size={20} />}
            title="No accounts yet"
            hint="Add your first Qoder PAT account to start routing requests through the pool."
            action={
              <button onClick={() => setShowAdd(true)} className="btn-primary">
                <Plus size={14} />
                Add Account
              </button>
            }
          />
        </Card>
      ) : currentAccounts.length === 0 ? (
        <Card>
          <EmptyState
            icon={activeTab === 'exhausted' ? <Wallet size={20} /> : <WalletMinimal size={20} />}
            title={activeTab === 'exhausted' ? 'No exhausted accounts' : 'No available accounts'}
            hint={activeTab === 'exhausted'
              ? 'All your accounts have remaining credits.'
              : 'All your accounts are currently exhausted.'}
          />
        </Card>
      ) : (
        <motion.div variants={stagger} className="grid md:grid-cols-2 gap-4">
          <AnimatePresence>
            {currentAccounts.map((acc) => (
              <AccountCard
                key={acc.id}
                acc={acc}
                quotaRefreshing={quotaRefreshingId === acc.id}
                quotaRefreshed={quotaRefreshedId === acc.id}
                showEmail={appSettings?.accounts_show_email ?? true}
                showTokens={appSettings?.accounts_show_tokens ?? true}
                showRequests={appSettings?.accounts_show_requests ?? true}
                onDelete={() => setPendingDelete(acc)}
                onRefreshQuota={() => handleRefreshQuota(acc.id)}
                onToggleEnabled={() => updateAccount.mutate({ id: acc.id, enabled: !acc.enabled })}
                onPriorityChange={(priority) => updateAccount.mutate({ id: acc.id, priority })}
                onReserveChange={(reserve_credits) => updateAccount.mutate({ id: acc.id, reserve_credits })}
              />
            ))}
          </AnimatePresence>
        </motion.div>
      )}

      {/* Remove confirm */}
      <Modal
        open={!!pendingDelete}
        onClose={() => !deleteAccount.isPending && setPendingDelete(null)}
        title="Remove account"
        subtitle="This removes the account from the pool. The Qoder PAT itself is not revoked."
      >
        <div className="space-y-4">
          {pendingDelete && (
            <div
              className="px-3 py-2.5 rounded-lg text-xs text-neutral-300"
              style={{ background: 'rgba(255,255,255,0.04)', border: '1px solid rgba(255,255,255,0.1)' }}
            >
              <div className="font-medium text-white truncate">{pendingDelete.name}</div>
              <div className="font-mono text-neutral-500 mt-0.5 truncate">{pendingDelete.pat_short}</div>
              {pendingDelete.email && (
                <div className="text-neutral-600 mt-0.5 truncate">{pendingDelete.email}</div>
              )}
            </div>
          )}

          {deleteAccount.isError && (
            <div
              className="px-3 py-2.5 rounded-lg text-xs text-red-300"
              style={{ background: 'rgba(239,68,68,0.08)', border: '1px solid rgba(239,68,68,0.3)' }}
            >
              {deleteAccount.error.message}
            </div>
          )}

          <div className="flex gap-3 pt-1">
            <button
              onClick={() => setPendingDelete(null)}
              disabled={deleteAccount.isPending}
              className="btn-ghost flex-1"
            >
              Cancel
            </button>
            <button
              onClick={handleConfirmDelete}
              disabled={deleteAccount.isPending}
              className="btn-danger flex-1"
            >
              {deleteAccount.isPending ? (
                <>
                  <span className="w-3.5 h-3.5 rounded-full border-2 border-white/20 border-t-white animate-spin" />
                  Removing…
                </>
              ) : (
                'Remove'
              )}
            </button>
          </div>
        </div>
      </Modal>

      {/* Add modal */}
      <Modal open={showAdd} onClose={() => setShowAdd(false)} title="Add Account" subtitle="Token is validated against Qoder before saving">
        <div className="space-y-4">
          <div>
            <label className="label">Account name <span className="text-neutral-600 font-normal">(optional)</span></label>
            <input
              className="input"
              placeholder="Leave empty to use the Qoder profile name"
              value={addForm.name}
              onChange={(e) => setAddForm({ ...addForm, name: e.target.value })}
            />
          </div>

          <div>
            <label className="label">Personal Access Token</label>
            <input
              className="input font-mono"
              placeholder="pt-..."
              type="password"
              value={addForm.pat_token}
              onChange={(e) => setAddForm({ ...addForm, pat_token: e.target.value })}
            />
            <p className="text-[11px] text-neutral-600 mt-1.5 flex items-center gap-1">
              Get yours at
              <a
                href="https://qoder.com/account/integrations"
                target="_blank"
                rel="noopener noreferrer"
                className="text-neutral-300 hover:text-white inline-flex items-center gap-0.5 transition-colors"
              >
                qoder.com/account/integrations <ArrowUpRight size={10} />
              </a>
            </p>
          </div>

          <div>
            <label className="label">Priority</label>
            <input
              type="number"
              className="input"
              value={addForm.priority}
              onChange={(e) => setAddForm({ ...addForm, priority: parseInt(e.target.value) || 0 })}
              min={0}
              max={100}
            />
            <p className="text-[11px] text-neutral-600 mt-1.5">Higher priority accounts are preferred in rotation.</p>
          </div>

          {addAccount.isError && (
            <div
              className="px-3 py-2.5 rounded-lg text-xs text-red-300"
              style={{ background: 'rgba(239,68,68,0.08)', border: '1px solid rgba(239,68,68,0.3)' }}
            >
              {addAccount.error.message}
            </div>
          )}

          <div className="flex gap-3 pt-1">
            <button onClick={() => setShowAdd(false)} className="btn-ghost flex-1">Cancel</button>
            <button
              onClick={handleAdd}
              disabled={!addForm.pat_token.trim() || addAccount.isPending}
              className="btn-primary flex-1"
            >
              {addAccount.isPending ? (
                <>
                  <span className="w-3.5 h-3.5 rounded-full border-2 border-black/20 border-t-black animate-spin" />
                  Validating…
                </>
              ) : (
                'Add Account'
              )}
            </button>
          </div>
        </div>
      </Modal>
    </motion.div>
  )
}
