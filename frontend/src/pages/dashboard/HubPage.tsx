// ============================================================================
// IMS 2.0 — Hub (landing page / launcher)
// Operational, not marketing: greeting + live snapshot + priority work
// (tasks + SOP checklists) + notifications + handoff inbox + module grid.
// ============================================================================

import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Send, AlertTriangle, ListChecks, Clock, CheckCircle2, ChevronRight } from 'lucide-react';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { useIsOnlineStore } from '../../hooks/useIsOnlineStore';
import { Icon } from '../../components/shell';
import { analyticsApi, tasksApi, clinicalApi } from '../../services/api';
import HandoffInboxCard from '../../components/handoffs/HandoffInboxCard';
import { HandoffUploadModal } from '../../components/handoffs/HandoffUploadModal';
import ClinicalHandoverCard from '../../components/handoffs/ClinicalHandoverCard';
import { NewTaskModal } from '../../components/tasks/NewTaskModal';
import { canSeeTeamTasks } from '../tasks/taskRoles';
import { toDate } from '../../utils/datetime';
import DashboardNotifications from '../../components/notifications/DashboardNotifications';
import OwnerDigestCard from '../../components/dashboard/OwnerDigestCard';
import TickerCard from '../../components/hub/TickerCard';
import { canOpenPath } from '../../components/layout/AppLayout';
import './HubPage.css';

interface HeroMeta {
  salesToday: string;
  salesDelta: string;
  openTasks: string;
  tasksDetail: string;
  queue: string;
  queueDetail: string;
}

interface PriorityTask {
  id: string;
  title: string;
  priority: string;
  due_at?: string | null;
}

interface SopTemplate {
  template_id: string;
  title: string;
  frequency?: string;
  estimated_time?: number;
}

const INR = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 0 });

// The tasks the Hub both counts as open AND lists (GET /tasks takes a comma list).
const OPEN_WORK = 'OPEN,IN_PROGRESS';

// Priority rank for sorting (P0 = most urgent).
const PRIORITY_RANK: Record<string, number> = { P0: 0, P1: 1, P2: 2, P3: 3, P4: 4 };

function formatINR(amount: number | undefined | null): string {
  if (!amount && amount !== 0) return '—';
  if (amount >= 100000) return `₹ ${(amount / 100000).toFixed(1)}L`;
  return `₹ ${INR.format(Math.round(amount))}`;
}

function humanDate(d: Date = new Date()): string {
  return d.toLocaleDateString('en-GB', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' });
}

// Human label for a due timestamp. Guards against absurd/missing values
// (bad stored due_at can otherwise render "4y left") -> returns null so the
// chip is simply hidden rather than showing a nonsense countdown.
function dueLabel(dueAt?: string | null): { text: string; overdue: boolean } | null {
  if (!dueAt) return null;
  // Saved as UTC with no zone mark: the shared reader, not `new Date`.
  const d = toDate(dueAt);
  if (!d) return null;
  const due = d.getTime();
  const diffMin = Math.round((due - Date.now()) / 60000);
  // Clamp out clearly-bad data: anything more than ~120 days out is treated
  // as unset (SLA windows top out at 1 week; months/years = corrupt data).
  if (diffMin > 120 * 24 * 60) return null;
  if (diffMin < 0) {
    const od = -diffMin;
    if (od < 60) return { text: `${od}m overdue`, overdue: true };
    if (od < 24 * 60) return { text: `${Math.round(od / 60)}h overdue`, overdue: true };
    return { text: `${Math.round(od / (60 * 24))}d overdue`, overdue: true };
  }
  if (diffMin < 60) return { text: `${diffMin}m left`, overdue: false };
  if (diffMin < 24 * 60) return { text: `${Math.round(diffMin / 60)}h left`, overdue: false };
  return { text: `${Math.round(diffMin / (60 * 24))}d left`, overdue: false };
}

interface ModuleCard {
  id: string;
  to: string;
  title: string;
  eyebrow: string;
  desc: string;
  iconName: keyof typeof Icon;
  meta: Array<[string, string]>;
  feature?: boolean;
  badge?: string;
  requireRoles?: string[]; // hide card unless user holds one of these
  moduleKey?: string; // hide card when the per-user module deny blocks it
}

export default function HubPage() {
  const auth = useAuth();
  const { user, hasRole, hasModuleAccess } = auth;
  const navigate = useNavigate();
  const toast = useToast();
  // OS-064: under an ONLINE store (BV-ONLINE-01 / WO-ONLINE-01) the Hub must
  // not frame a virtual storefront as a shop floor — the clinical-queue hero
  // and the POS/Clinical cards are swapped for online-store surfaces below.
  // Display-only: no POS or billing logic changes.
  const isOnlineStoreActive = useIsOnlineStore();
  const teamTasks = canSeeTeamTasks(user?.roles);
  // Where the Hub's task figure and list lead: a manager's count is the whole
  // shop's, so Team; everyone else's is their own, so Mine.
  const tasksHome = teamTasks ? '/tasks/team' : '/tasks/mine';
  const [meta, setMeta] = useState<HeroMeta>({
    salesToday: '—',
    salesDelta: '',
    openTasks: '—',
    tasksDetail: '',
    queue: '—',
    queueDetail: '',
  });

  // Priority work surfaced above the fold.
  const [priorityTasks, setPriorityTasks] = useState<PriorityTask[]>([]);
  const [sopTemplates, setSopTemplates] = useState<SopTemplate[]>([]);
  const [loadingWork, setLoadingWork] = useState(true);
  // A read that failed is said so -- never "all caught up" / "no checklists".
  const [tasksFailed, setTasksFailed] = useState(false);
  const [sopsFailed, setSopsFailed] = useState(false);

  // "Send a file" now routes through the TASK flow (owner item #5): sharing a
  // file = creating a task assigned to someone with the file attached. The
  // button opens a file picker, then NewTaskModal pre-seeded with that file.
  const [showShareFile, setShowShareFile] = useState(false);
  const [shareFile, setShareFile] = useState<File | null>(null);
  const shareFileInputRef = useRef<HTMLInputElement>(null);
  // Kept for the handoff INBOX card (existing received-file cards still render);
  // bumped to refetch it.
  const [inboxRefreshKey, setInboxRefreshKey] = useState(0);
  const [showHandoffUpload, setShowHandoffUpload] = useState(false);

  const MAX_SHARE_BYTES = 25 * 1024 * 1024; // 25 MB — matches backend cap

  const onPickShareFile = (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0] ?? null;
    // Allow re-picking the same file next time.
    e.target.value = '';
    if (!f) return;
    const okType = f.type.startsWith('image/') || f.type === 'application/pdf';
    if (!okType) {
      toast.error('Only images or PDF files can be shared.');
      return;
    }
    if (f.size > MAX_SHARE_BYTES) {
      toast.error('File exceeds the 25 MB cap.');
      return;
    }
    setShareFile(f);
    setShowShareFile(true);
  };

  // Fire-and-forget — resilient to 404/500; show placeholders on failure.
  useEffect(() => {
    let cancelled = false;

    analyticsApi
      .getDashboardSummary('today', user?.activeStoreId)
      .then((r: any) => {
        if (cancelled) return;
        const rev = r?.revenue?.total ?? r?.total_revenue ?? r?.revenue;
        const change = r?.revenue?.change_percent ?? r?.change_percent;
        setMeta((m) => ({
          ...m,
          salesToday: rev != null ? formatINR(rev) : '—',
          salesDelta:
            typeof change === 'number'
              ? `${change > 0 ? '+' : ''}${change.toFixed(1)}% vs 4-wk avg`
              : '',
        }));
      })
      .catch(() => {});

    tasksApi
      .getTaskSummary(user?.activeStoreId)
      .then((r: any) => {
        if (cancelled) return;
        const overdue = r?.overdue ?? r?.counts?.overdue ?? 0;
        const p1 = r?.p1 ?? r?.counts?.p1 ?? r?.high_priority ?? 0;
        setMeta((m) => ({
          ...m,
          tasksDetail:
            overdue || p1
              ? `${overdue || 0} overdue · ${p1 || 0} P1`
              : '',
        }));
      })
      .catch(() => {});

    // OS-064: an ONLINE store has no walk-in clinical queue — skip the read
    // (the hero renders the online-channel tile instead).
    if (user?.activeStoreId && !isOnlineStoreActive) {
      clinicalApi
        .getQueue(user.activeStoreId)
        .then((r: any) => {
          if (cancelled) return;
          const list: any[] = Array.isArray(r) ? r : r?.queue ?? [];
          const waiting = list.filter((q) => q?.status === 'Waiting' || q?.status === 'waiting').length;
          const inExam = list.filter((q) => q?.status === 'In exam' || q?.status === 'in_exam').length;
          setMeta((m) => ({
            ...m,
            queue: String(waiting || list.length || 0),
            queueDetail: inExam ? `${inExam} in exam` : '',
          }));
        })
        .catch(() => {});
    }

    // Priority work: top open tasks (most-urgent first) + SOP checklists.
    // 'Open Tasks' is this SAME request's server total, so the figure and the
    // list can never disagree: open = not started yet + started.
    setLoadingWork(true);
    Promise.allSettled([
      // Below manager the server lists only your OWN tasks (owner 09-03), so
      // ask for them at every shop you reach: a catalogue manager's receipt
      // task sits at the receipt's shop, not the one active here.
      tasksApi.getTasks(
        user?.activeStoreId && teamTasks
          ? { store_id: user.activeStoreId, status: OPEN_WORK }
          : { status: OPEN_WORK }
      ),
      tasksApi.getSopTemplates(
        user?.activeStoreId
          ? { storeId: user.activeStoreId, activeOnly: true }
          : { activeOnly: true }
      ),
    ]).then(([tRes, sRes]) => {
      if (cancelled) return;
      setTasksFailed(tRes.status === 'rejected');
      setSopsFailed(sRes.status === 'rejected');
      if (tRes.status === 'fulfilled') {
        const data: any = tRes.value;
        const list: any[] = Array.isArray(data) ? data : data?.tasks ?? [];
        setMeta((m) => ({ ...m, openTasks: String(data?.total ?? list.length) }));
        const mapped: PriorityTask[] = list.map((t) => ({
          id: t.id ?? t.task_id ?? '',
          title: t.title ?? 'Untitled task',
          priority: String(t.priority ?? 'P3').toUpperCase(),
          due_at: t.due_at ?? null,
        }));
        mapped.sort((a, b) => {
          const ra = PRIORITY_RANK[a.priority] ?? 9;
          const rb = PRIORITY_RANK[b.priority] ?? 9;
          if (ra !== rb) return ra - rb;
          const da = toDate(a.due_at)?.getTime() ?? Infinity;
          const db = toDate(b.due_at)?.getTime() ?? Infinity;
          return da - db;
        });
        setPriorityTasks(mapped.slice(0, 5));
      }
      if (sRes.status === 'fulfilled') {
        const data: any = sRes.value;
        const list: any[] = data?.templates ?? (Array.isArray(data) ? data : []);
        setSopTemplates(
          list.slice(0, 5).map((s: any) => ({
            template_id: s.template_id ?? s.id ?? '',
            title: s.title ?? 'Checklist',
            frequency: s.frequency,
            estimated_time: s.estimated_time,
          }))
        );
      }
      setLoadingWork(false);
    });

    return () => {
      cancelled = true;
    };
  }, [user?.activeStoreId, isOnlineStoreActive, teamTasks]);

  const today = useMemo(() => humanDate(), []);
  const firstName = (user?.name ?? '').split(/\s+/)[0] ?? '';

  // OS-064: the two floor-operation feature cards (POS "Most used", Clinical)
  // make no sense for a virtual store — swap them for the Online Store hub and
  // Online Orders, role-gated to mirror their /online-store ProtectedRoutes.
  const featureCards: ModuleCard[] = isOnlineStoreActive
    ? [
        {
          id: 'online-store',
          to: '/online-store',
          title: 'Online Store',
          eyebrow: 'Storefront',
          desc: 'Products/PIM, collections, mega-menu, stock tally and the Shopify sync panel — the storefront back office.',
          iconName: 'store',
          meta: [['Today', meta.salesToday], ['Tasks', meta.openTasks]],
          feature: true,
          badge: 'Online store',
          requireRoles: ['SUPERADMIN', 'ADMIN', 'CATALOG_MANAGER', 'DESIGN_MANAGER'],
          moduleKey: 'ecommerce',
        },
        {
          id: 'online-orders',
          to: '/online-store/orders',
          title: 'Online Orders',
          eyebrow: 'Web orders',
          desc: 'Shopify orders flowing into the IMS books — mapping status, Rx holds and re-map for anything that failed to book.',
          iconName: 'receipt',
          meta: [['Channel', 'ONLINE'], ['Sales · Today', meta.salesToday]],
          feature: true,
          requireRoles: ['SUPERADMIN', 'ADMIN', 'CATALOG_MANAGER', 'DESIGN_MANAGER'],
          moduleKey: 'ecommerce',
        },
      ]
    : [
        {
          id: 'pos',
          to: '/pos/new',
          title: 'POS',
          eyebrow: 'Checkout',
          desc: 'Guided checkout with Rx intake, split payments, hold & recall, overall discount, and printable invoice + workshop handoff.',
          iconName: 'cart',
          meta: [['Today', meta.salesToday], ['Queue', meta.queue], ['Tasks', meta.openTasks]],
          feature: true,
          badge: 'Most used',
        },
        {
          id: 'clinical',
          to: '/clinical',
          title: 'Clinical',
          eyebrow: 'Eye exam',
          desc: 'Optometrist queue, A5 Rx card, refraction form, handoff to POS with family & external-doctor flags.',
          iconName: 'eye',
          meta: [['Queue', meta.queue], ['Detail', meta.queueDetail || '—']],
          feature: true,
        },
      ];

  const modules: ModuleCard[] = [
    ...featureCards,
    // D7b: a counter role cannot open the Inventory module but can open the
    // read-only Stock lookup - asked of the two routes' own gates, so the
    // card never lands a SALES_STAFF / CASHIER / OPTOMETRIST on /unauthorized.
    !canOpenPath(auth, '/inventory') && canOpenPath(auth, '/inventory/lookup')
      ? {
          id: 'inventory',
          to: '/inventory/lookup',
          title: 'Stock lookup',
          eyebrow: 'Stock',
          desc: 'How many at this shop, every other shop and in transit, with colours and sizes. Read-only.',
          iconName: 'box',
          meta: [['Search', 'Model, SKU, barcode']],
        }
      : {
          id: 'inventory',
          to: '/inventory',
          title: 'Inventory',
          eyebrow: 'Stock',
          desc: 'Live stock by SKU, lens power matrix, cycle count, non-moving flags, inter-store transfer.',
          iconName: 'box',
          meta: [['Browse', 'SKU + stock']],
        },
    {
      id: 'tasks',
      to: tasksHome,
      title: 'Tasks & SOPs',
      eyebrow: 'Ops',
      desc: 'P0–P4 priorities with countdown timers and auto-escalation tied to SOPs.',
      iconName: 'check',
      meta: [['Open', meta.openTasks], ['Status', meta.tasksDetail || 'See board']],
    },
    {
      id: 'reports',
      to: '/reports',
      title: 'Reports',
      eyebrow: 'Analytics',
      desc: 'Day-end close, MoM & YoY trends, sell-through by category, aging cohorts.',
      iconName: 'chart',
      meta: [['Today', meta.salesToday], ['Trend', meta.salesDelta || '—']],
    },
    {
      id: 'customers',
      to: '/customers',
      title: 'Customers',
      eyebrow: 'CRM',
      desc: 'Customer 360, segmentation, loyalty tiers, referrals, NPS, and prescription family view.',
      iconName: 'users',
      meta: [['360', 'profile view'], ['Follow-ups', 'Rx reminders']],
    },
    {
      id: 'jarvis',
      to: '/jarvis',
      title: 'Jarvis',
      eyebrow: 'Automation · Superadmin',
      desc: '8 agents (JARVIS, CORTEX, SENTINEL, PIXEL, MEGAPHONE, ORACLE, TASKMASTER, NEXUS) watching stock, pricing, escalations, Rx.',
      iconName: 'cpu',
      // Canonical 8 agents — the live count is fetched by the Jarvis
      // page itself (not here) so the Hub card just states the roster
      // size. If the Hub ever wires a live count, prefer "N/8 live"
      // from /api/v1/jarvis/agents/diagnostic (single source of truth).
      meta: [['Agents', '8 total'], ['Scope', 'Superadmin only']],
      badge: 'Super-admin',
      requireRoles: ['SUPERADMIN'],
    },
    {
      id: 'setup',
      to: '/settings',
      title: 'Store Setup',
      eyebrow: 'Configuration',
      desc: 'Deep feature toggles, GST & billing, print templates, role matrix, audit log.',
      iconName: 'settings',
      meta: [['Toggles', 'Feature gates'], ['Store', user?.activeStoreId ?? '—']],
    },
  ];

  const visibleModules = modules.filter((m) => {
    // #949-1: a per-user module deny hides the card even when the role gate
    // would allow it — mirrors the nav item + /online-store route guard.
    // hasModuleAccess is deny-only (never grants), so the role check still runs.
    if (m.moduleKey && !hasModuleAccess(m.moduleKey)) return false;
    // R08: a card is offered only when its destination's own route gate lets
    // this person in (the same check ProtectedRoute runs), so no card lands
    // an Accountant on /unauthorized from POS, Clinical or Customers.
    if (!canOpenPath(auth, m.to)) return false;
    if (!m.requireRoles) return true;
    return m.requireRoles.some((r) => hasRole([r as any]));
  });

  return (
    <div className="hub-bg">
      <section className="hub-hero">
        <div>
          <div className="eyebrow">Better Vision · IMS 2.0 · {today}</div>
          <h1 className="hub-h1 hub-h1-compact">
            {firstName ? <>Welcome back, <em>{firstName}</em>.</> : 'Welcome back.'}
          </h1>
          <p className="hub-sub">Here's what needs you today.</p>
          <div style={{ marginTop: 14 }}>
            <input
              ref={shareFileInputRef}
              type="file"
              accept="image/*,application/pdf"
              style={{ display: 'none' }}
              onChange={onPickShareFile}
            />
            <button
              type="button"
              onClick={() => shareFileInputRef.current?.click()}
              className="btn sm"
              style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
              title="Share a file as a task assigned to a colleague"
            >
              <Send className="w-3.5 h-3.5" />
              Send a file
            </button>
          </div>
        </div>
        <div className="hub-meta-grid">
          <div>
            <div className="k">Sales · Today</div>
            <div className="v figure">{meta.salesToday}</div>
            {meta.salesDelta && <div className="sm">{meta.salesDelta}</div>}
          </div>
          <div>
            <div className="k">Open Tasks</div>
            <div className="v figure">{meta.openTasks}</div>
            {meta.tasksDetail && <div className="sm">{meta.tasksDetail}</div>}
          </div>
          {isOnlineStoreActive ? (
            // OS-064: no walk-in queue on a virtual store — say what this store
            // IS instead of showing a clinical queue that can never fill.
            <div>
              <div className="k">Channel</div>
              <div className="v figure">Online</div>
              <div className="sm">Web storefront — no walk-ins</div>
            </div>
          ) : (
            <div>
              <div className="k">Queue</div>
              <div className="v figure">
                {meta.queue}
                {meta.queueDetail && <span className="hub-meta-sub"> / {meta.queueDetail}</span>}
              </div>
              <div className="sm">Clinical</div>
            </div>
          )}
        </div>
      </section>

      {/* F34 monthly-target ticker — shown to EVERY role; the view is
          privacy-stratified server-side (floor staff see % only, no rupees). */}
      <section style={{ marginBottom: 18 }}>
        <TickerCard />
      </section>

      {/* Owner digest — day-close snapshot, SUPERADMIN / ADMIN only. */}
      {hasRole(['SUPERADMIN', 'ADMIN']) && (
        <section style={{ marginBottom: 18 }}>
          <OwnerDigestCard storeId={user?.activeStoreId} />
        </section>
      )}

      {/* Priority work: tasks + SOP checklists */}
      <section className="hub-work-row">
        <div className="hub-work-card">
          <div className="hub-work-head">
            <span className="hub-work-title">
              <AlertTriangle size={16} /> Priority tasks
            </span>
            <button className="hub-work-link" onClick={() => navigate(tasksHome)}>
              View all <ChevronRight size={14} />
            </button>
          </div>
          {loadingWork ? (
            <p className="hub-work-empty">Loading…</p>
          ) : tasksFailed ? (
            <p className="hub-work-empty" role="alert">Tasks could not be loaded. Refresh to try again.</p>
          ) : priorityTasks.length === 0 ? (
            <p className="hub-work-empty">
              <CheckCircle2 size={16} /> Nothing urgent — you're all caught up.
            </p>
          ) : (
            <ul className="hub-task-list">
              {priorityTasks.map((t) => {
                const due = dueLabel(t.due_at);
                return (
                  <li key={t.id || t.title}>
                    <button className="hub-task-row" onClick={() => navigate(tasksHome)}>
                      <span className={`hub-prio hub-prio-${t.priority.toLowerCase()}`}>
                        {t.priority}
                      </span>
                      <span className="hub-task-name">{t.title}</span>
                      {due && (
                        <span className={`hub-task-due${due.overdue ? ' is-overdue' : ''}`}>
                          <Clock size={12} /> {due.text}
                        </span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        <div className="hub-work-card">
          <div className="hub-work-head">
            <span className="hub-work-title">
              <ListChecks size={16} /> Today's checklists
            </span>
            <button className="hub-work-link" onClick={() => navigate('/tasks/checklists')}>
              Open <ChevronRight size={14} />
            </button>
          </div>
          {loadingWork ? (
            <p className="hub-work-empty">Loading…</p>
          ) : sopsFailed ? (
            <p className="hub-work-empty" role="alert">Checklists could not be loaded. Refresh to try again.</p>
          ) : sopTemplates.length === 0 ? (
            <p className="hub-work-empty">No checklists assigned to this store yet.</p>
          ) : (
            <ul className="hub-sop-list">
              {sopTemplates.map((s) => (
                <li key={s.template_id || s.title}>
                  <button className="hub-sop-row" onClick={() => navigate('/tasks/checklists')}>
                    <span className="hub-sop-name">{s.title}</span>
                    <span className="hub-sop-meta">
                      {s.frequency ? s.frequency.toLowerCase() : ''}
                      {s.estimated_time ? ` · ${s.estimated_time}m` : ''}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </section>

      {/* Notifications snapshot — links to the full Notifications screen. */}
      <section style={{ marginBottom: 18 }}>
        <DashboardNotifications />
      </section>

      {/* Handoff inbox — only renders when the user has at least one card.
          Salvage 2026-08-31: the SEND door existed on the backend + this
          inbox, but no screen ever mounted the upload modal — wired here. */}
      <section style={{ marginBottom: 6, display: 'flex', justifyContent: 'flex-end' }}>
        <button type="button" className="btn sm" onClick={() => setShowHandoffUpload(true)}>
          Send a handoff
        </button>
      </section>
      <HandoffInboxCard refreshKey={inboxRefreshKey} />
      {showHandoffUpload && (
        <HandoffUploadModal
          isOpen={showHandoffUpload}
          onClose={() => setShowHandoffUpload(false)}
          onSent={() => {
            setShowHandoffUpload(false);
            setInboxRefreshKey((k) => k + 1);
          }}
        />
      )}

      {/* F50: clinical -> retail handovers — only renders when the sales floor
          has at least one active CLINICAL_RX from optometry. */}
      <ClinicalHandoverCard refreshKey={inboxRefreshKey} />

      <section className="modules">
        <div className="section-head">
          <span className="eyebrow">Workspaces</span>
          <span className="line" />
          <span className="sub">{visibleModules.length} modules · role-gated</span>
        </div>

        {visibleModules.map((m) => {
          const IconCmp = Icon[m.iconName];
          return (
            <Link
              key={m.id}
              to={m.to}
              className={'mod-card' + (m.feature ? ' feature' : '')}
            >
              {m.badge && <span className="mod-badge">{m.badge}</span>}
              <div className="mod-head">
                <div className="mod-icon">
                  <IconCmp />
                </div>
              </div>
              <div className="eyebrow">{m.eyebrow}</div>
              <h3 className="mod-title">{m.title}</h3>
              <p className="mod-desc">{m.desc}</p>
              <div className="mod-meta">
                {m.meta.map(([k, v]) => (
                  <div key={k}>
                    <span>{k}</span>
                    <strong>{v}</strong>
                  </div>
                ))}
              </div>
            </Link>
          );
        })}
      </section>

      {/* "Send a file" now creates a TASK that carries the file (owner item
          #5). The picked file is pre-attached; the user assigns an owner and
          the colleague gets it as a task they can download. */}
      <NewTaskModal
        isOpen={showShareFile}
        initialFile={shareFile}
        heading="Share a file"
        subheading="Sharing a file creates a task for a colleague with the file attached."
        onClose={() => {
          setShowShareFile(false);
          setShareFile(null);
        }}
        onCreated={() => {
          // Refresh the work row so the new task shows up. Closing is
          // onClose's job (the modal calls it on success): a 409 "already
          // saved with earlier details" also refreshes, and must keep the
          // form open with that message (D49).
          setInboxRefreshKey((k) => k + 1);
        }}
      />
    </div>
  );
}

export { HubPage };
