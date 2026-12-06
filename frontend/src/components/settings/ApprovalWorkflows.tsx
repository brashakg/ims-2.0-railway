// ============================================================================
// IMS 2.0 - Approval Workflows Configuration
// ============================================================================
// Configure approval rules for discounts, refunds, POs, stock adjustments,
// and credit sales. Designed for Indian optical retail ERP.

import { useState, useCallback, useEffect, useId } from 'react';
import {
  Shield,
  ShieldCheck,
  ShieldAlert,
  ChevronDown,
  ChevronUp,
  Check,
  Clock,
  Bell,
  BellOff,
  Save,
  Loader2,
  AlertTriangle,
  BadgePercent,
  RotateCcw,
  PackageMinus,
  CreditCard,
  User,
  CalendarClock,
  ToggleLeft,
  ToggleRight,
  Info,
} from 'lucide-react';
import { Link } from 'react-router-dom';
import { useToast } from '../../context/ToastContext';
import { settingsApi } from '../../services/api/settings';
import { useAuth } from '../../context/AuthContext';
import { ApprovalPinSection } from './ApprovalPinSection';

// Roles that may configure approval workflow rules. Approvers below ADMIN can
// still set their own PIN (the section below the rules), but the rule-config UI
// stays HQ-only.
const WORKFLOW_CONFIG_ROLES = ['SUPERADMIN', 'ADMIN'];

// ============================================================================
// Types
// ============================================================================

interface ApprovalWorkflow {
  id: string;
  type: string;
  name: string;
  description: string;
  isEnabled: boolean;
  thresholdType: 'AMOUNT' | 'PERCENTAGE' | 'ALWAYS';
  thresholdValue?: number;
  approverRoles: string[];
  escalationTimeout?: number;
  notifyOnRequest: boolean;
  notifyOnApproval: boolean;
}

// ============================================================================
// Constants
// ============================================================================

const APPROVER_ROLES = [
  { value: 'SUPERADMIN', label: 'Super Admin' },
  { value: 'ADMIN', label: 'Admin' },
  { value: 'AREA_MANAGER', label: 'Area Manager' },
  { value: 'STORE_MANAGER', label: 'Store Manager' },
  { value: 'ACCOUNTANT', label: 'Accountant' },
] as const;

const WORKFLOW_ICONS: Record<string, typeof Shield> = {
  DISCOUNT_APPROVAL: BadgePercent,
  REFUND_APPROVAL: RotateCcw,
  STOCK_ADJUSTMENT: PackageMinus,
  CREDIT_SALE: CreditCard,
};

// ============================================================================
// Helper Functions
// ============================================================================

function formatThreshold(workflow: ApprovalWorkflow): string {
  if (workflow.thresholdType === 'ALWAYS') return 'Always required';
  if (workflow.thresholdType === 'PERCENTAGE' && workflow.thresholdValue != null) {
    return `When > ${workflow.thresholdValue}%`;
  }
  if (workflow.thresholdType === 'AMOUNT' && workflow.thresholdValue != null) {
    return `When > \u20B9${workflow.thresholdValue.toLocaleString('en-IN')}`;
  }
  return 'Not configured';
}

function formatRoles(roles: string[]): string {
  return roles
    .map((r) => APPROVER_ROLES.find((ar) => ar.value === r)?.label ?? r)
    .join(', ');
}

// ============================================================================
// Sub-Components
// ============================================================================

function WorkflowCard({
  workflow,
  onToggle,
  onSave,
}: {
  workflow: ApprovalWorkflow;
  onToggle: (id: string) => void;
  onSave: (updated: ApprovalWorkflow) => Promise<void>;
}) {
  const [expanded, setExpanded] = useState(false);
  const [editing, setEditing] = useState<ApprovalWorkflow>(workflow);
  const timeoutId = useId();
  const triggerId = useId();
  const [saving, setSaving] = useState(false);
  const toast = useToast();
  const Icon = WORKFLOW_ICONS[workflow.type] ?? Shield;

  const handleSave = useCallback(async () => {
    setSaving(true);
    try {
      await onSave(editing);
      setExpanded(false);
      toast.success(`${editing.name} configuration saved successfully.`);
    } catch {
      toast.error(`Failed to save ${editing.name} configuration.`);
    } finally {
      setSaving(false);
    }
  }, [editing, onSave, toast]);

  const handleRoleToggle = useCallback(
    (role: string) => {
      setEditing((prev) => {
        const roles = prev.approverRoles.includes(role)
          ? prev.approverRoles.filter((r) => r !== role)
          : [...prev.approverRoles, role];
        return { ...prev, approverRoles: roles };
      });
    },
    []
  );

  return (
    <div
      className={`border rounded-lg bg-white shadow-sm transition-all ${
        workflow.isEnabled ? 'border-gray-200' : 'border-gray-100 opacity-75'
      }`}
    >
      {/* Card Header */}
      <div className="p-4">
        <div className="flex items-start gap-3">
          <div
            className={`mt-0.5 p-2.5 rounded-lg shrink-0 ${
              workflow.isEnabled
                ? 'bg-indigo-50 text-indigo-600'
                : 'bg-gray-100 text-gray-500'
            }`}
          >
            <Icon className="w-5 h-5" />
          </div>
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2">
              <h3 className="text-sm font-semibold text-gray-900">
                {workflow.name}
              </h3>
              {workflow.isEnabled ? (
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-green-50 text-green-700">
                  <ShieldCheck className="w-3 h-3" />
                  Active
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-500">
                  <ShieldAlert className="w-3 h-3" />
                  Inactive
                </span>
              )}
            </div>
            <p className="mt-1 text-xs text-gray-500 line-clamp-2">
              {workflow.description}
            </p>
            <div className="mt-2 flex items-center gap-4 text-xs text-gray-600">
              <span className="inline-flex items-center gap-1">
                <AlertTriangle className="w-3 h-3 text-amber-500" />
                {formatThreshold(workflow)}
              </span>
              <span className="inline-flex items-center gap-1">
                <User className="w-3 h-3 text-blue-500" />
                {formatRoles(workflow.approverRoles)}
              </span>
              {workflow.escalationTimeout != null && (
                <span className="inline-flex items-center gap-1">
                  <CalendarClock className="w-3 h-3 text-purple-500" />
                  Escalate in {workflow.escalationTimeout}h
                </span>
              )}
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              onClick={() => onToggle(workflow.id)}
              className="p-1 rounded-md hover:bg-gray-100 transition-colors"
              title={workflow.isEnabled ? 'Disable workflow' : 'Enable workflow'}
            >
              {workflow.isEnabled ? (
                <ToggleRight className="w-7 h-7 text-green-600" />
              ) : (
                <ToggleLeft className="w-7 h-7 text-gray-500" />
              )}
            </button>
            <button
              onClick={() => {
                setExpanded(!expanded);
                if (!expanded) setEditing(workflow);
              }}
              className="p-1.5 text-gray-500 hover:text-gray-600 hover:bg-gray-100 rounded-md transition-colors"
              title={expanded ? 'Collapse' : 'Configure'}
            >
              {expanded ? (
                <ChevronUp className="w-4 h-4" />
              ) : (
                <ChevronDown className="w-4 h-4" />
              )}
            </button>
          </div>
        </div>
      </div>

      {/* Expanded Configuration */}
      {expanded && (
        <div className="border-t border-gray-100 bg-gray-50/50 p-4 space-y-5">
          {/* Threshold Configuration */}
          <div>
            <label htmlFor={triggerId} className="block text-xs font-semibold text-gray-700 mb-2">
              Trigger Condition
            </label>
            <div className="flex items-center gap-3">
              <select
                id={triggerId}
                value={editing.thresholdType}
                onChange={(e) =>
                  setEditing((prev) => ({
                    ...prev,
                    thresholdType: e.target.value as ApprovalWorkflow['thresholdType'],
                    thresholdValue:
                      e.target.value === 'ALWAYS' ? undefined : prev.thresholdValue ?? 0,
                  }))
                }
                className="px-3 py-2 border border-gray-300 rounded-md text-sm bg-white focus:ring-2 focus:ring-indigo-500 focus:border-indigo-500 outline-none"
              >
                <option value="ALWAYS">Always Required</option>
                <option value="PERCENTAGE">Percentage Threshold</option>
                <option value="AMOUNT">Amount Threshold (\u20B9)</option>
              </select>
              {editing.thresholdType !== 'ALWAYS' && (
                <div className="relative">
                  {editing.thresholdType === 'AMOUNT' && (
                    <span className="absolute left-3 top-1/2 -translate-y-1/2 text-sm text-gray-500">
                      \u20B9
                    </span>
                  )}
                  <input
                    type="number"
                    min={0}
                    aria-label={editing.thresholdType === 'AMOUNT' ? 'Threshold amount (₹)' : 'Threshold percentage'}
                    value={editing.thresholdValue ?? 0}
                    onChange={(e) =>
                      setEditing((prev) => ({
                        ...prev,
                        thresholdValue: Number(e.target.value),
                      }))
                    }
                    className={`w-36 py-2 border border-gray-300 rounded-md text-sm bg-white focus:ring-2 focus:ring-indigo-500 focus:border-indigo-500 outline-none ${
                      editing.thresholdType === 'AMOUNT' ? 'pl-7 pr-3' : 'px-3'
                    }`}
                  />
                  {editing.thresholdType === 'PERCENTAGE' && (
                    <span className="absolute right-3 top-1/2 -translate-y-1/2 text-sm text-gray-500">
                      %
                    </span>
                  )}
                </div>
              )}
            </div>
            {editing.thresholdType === 'PERCENTAGE' && (
              <p className="mt-1.5 text-xs text-gray-500 flex items-center gap-1">
                <Info className="w-3 h-3" />
                Approval required when discount exceeds {editing.thresholdValue ?? 0}%
              </p>
            )}
            {editing.thresholdType === 'AMOUNT' && (
              <p className="mt-1.5 text-xs text-gray-500 flex items-center gap-1">
                <Info className="w-3 h-3" />
                Approval required for amounts above \u20B9
                {(editing.thresholdValue ?? 0).toLocaleString('en-IN')}
              </p>
            )}
          </div>

          {/* Approver Roles */}
          <div>
            <label className="block text-xs font-semibold text-gray-700 mb-2">
              Approver Roles
            </label>
            <div className="flex flex-wrap gap-2">
              {APPROVER_ROLES.map((role) => {
                const isSelected = editing.approverRoles.includes(role.value);
                return (
                  <button
                    key={role.value}
                    onClick={() => handleRoleToggle(role.value)}
                    className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md text-xs font-medium border transition-colors ${
                      isSelected
                        ? 'bg-indigo-50 text-indigo-700 border-indigo-300 hover:bg-indigo-100'
                        : 'bg-white text-gray-600 border-gray-200 hover:bg-gray-50'
                    }`}
                  >
                    {isSelected && <Check className="w-3 h-3" />}
                    {role.label}
                  </button>
                );
              })}
            </div>
            {editing.approverRoles.length === 0 && (
              <p className="mt-1.5 text-xs text-red-500 flex items-center gap-1">
                <AlertTriangle className="w-3 h-3" />
                At least one approver role must be selected.
              </p>
            )}
          </div>

          {/* Escalation Timeout */}
          <div>
            <label htmlFor={timeoutId} className="block text-xs font-semibold text-gray-700 mb-2">
              Auto-Escalation Timeout
            </label>
            <div className="flex items-center gap-2">
              <input
                id={timeoutId}
                type="number"
                min={0}
                max={168}
                value={editing.escalationTimeout ?? 0}
                onChange={(e) =>
                  setEditing((prev) => ({
                    ...prev,
                    escalationTimeout: Number(e.target.value) || undefined,
                  }))
                }
                className="w-24 px-3 py-2 border border-gray-300 rounded-md text-sm bg-white focus:ring-2 focus:ring-indigo-500 focus:border-indigo-500 outline-none"
              />
              <span className="text-sm text-gray-500">
                hours before escalating to next level
              </span>
            </div>
            <p className="mt-1.5 text-xs text-gray-500 flex items-center gap-1">
              <Info className="w-3 h-3" />
              Set to 0 to disable auto-escalation.
            </p>
          </div>

          {/* Notification Toggles */}
          <div>
            <label className="block text-xs font-semibold text-gray-700 mb-2">
              Notifications
            </label>
            <div className="flex items-center gap-6">
              <label className="inline-flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={editing.notifyOnRequest}
                  onChange={(e) =>
                    setEditing((prev) => ({
                      ...prev,
                      notifyOnRequest: e.target.checked,
                    }))
                  }
                  className="w-4 h-4 text-indigo-600 border-gray-300 rounded focus:ring-indigo-500"
                />
                <span className="text-sm text-gray-700 inline-flex items-center gap-1">
                  <Bell className="w-3.5 h-3.5 text-gray-500" />
                  Notify on new request
                </span>
              </label>
              <label className="inline-flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={editing.notifyOnApproval}
                  onChange={(e) =>
                    setEditing((prev) => ({
                      ...prev,
                      notifyOnApproval: e.target.checked,
                    }))
                  }
                  className="w-4 h-4 text-indigo-600 border-gray-300 rounded focus:ring-indigo-500"
                />
                <span className="text-sm text-gray-700 inline-flex items-center gap-1">
                  {editing.notifyOnApproval ? (
                    <Bell className="w-3.5 h-3.5 text-gray-500" />
                  ) : (
                    <BellOff className="w-3.5 h-3.5 text-gray-500" />
                  )}
                  Notify on approval/rejection
                </span>
              </label>
            </div>
          </div>

          {/* Save Button */}
          <div className="flex items-center justify-end gap-3 pt-2 border-t border-gray-200">
            <button
              onClick={() => {
                setEditing(workflow);
                setExpanded(false);
              }}
              className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800 transition-colors"
            >
              Cancel
            </button>
            <button
              onClick={handleSave}
              disabled={saving || editing.approverRoles.length === 0}
              className="inline-flex items-center gap-2 px-4 py-2 bg-indigo-600 text-white text-sm font-medium rounded-md hover:bg-indigo-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              {saving ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                <Save className="w-4 h-4" />
              )}
              Save Configuration
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

// ============================================================================
// Main Component
// ============================================================================

export function ApprovalWorkflows() {
  const toast = useToast();
  const { user } = useAuth();
  const [workflows, setWorkflows] = useState<ApprovalWorkflow[]>([]);
  const [loadingWorkflows, setLoadingWorkflows] = useState(true);

  // The workflow-config UI (thresholds, approver roles) is HQ-only; the PIN
  // section below is available to every approver who reaches this tab.
  const canConfigureWorkflows = (user?.roles || []).some((r) =>
    WORKFLOW_CONFIG_ROLES.includes(r),
  );

  // Load workflows from backend on mount (only when the user can see them).
  useEffect(() => {
    if (!canConfigureWorkflows) {
      setLoadingWorkflows(false);
      return;
    }
    let cancelled = false;
    setLoadingWorkflows(true);
    settingsApi
      .getApprovalWorkflows()
      .then((data) => {
        if (!cancelled && data.workflows && data.workflows.length > 0) {
          setWorkflows(data.workflows as ApprovalWorkflow[]);
        }
      })
      .catch(() => {
        // On failure, workflows stays empty (no fabricated fallback)
      })
      .finally(() => {
        if (!cancelled) setLoadingWorkflows(false);
      });
    return () => {
      cancelled = true;
    };
  }, [canConfigureWorkflows]);

  const activeCount = workflows.filter((w) => w.isEnabled).length;

  const handleToggle = useCallback(
    async (id: string) => {
      const next = workflows.map((w) => {
        if (w.id !== id) return w;
        return { ...w, isEnabled: !w.isEnabled };
      });
      setWorkflows(next);
      const toggled = next.find((w) => w.id === id)!;
      toast.info(`${toggled.name} ${toggled.isEnabled ? 'enabled' : 'disabled'}.`);
      try {
        await settingsApi.updateApprovalWorkflows(next);
      } catch {
        // Revert on failure
        setWorkflows(workflows);
        toast.error(`Failed to toggle ${toggled.name}.`);
      }
    },
    [workflows, toast]
  );

  const handleSave = useCallback(
    async (updated: ApprovalWorkflow): Promise<void> => {
      const next = workflows.map((w) => (w.id === updated.id ? updated : w));
      await settingsApi.updateApprovalWorkflows(next);
      setWorkflows(next);
    },
    [workflows]
  );

  return (
    <div className="space-y-6">
      {/* Your approval PIN — available to every approver who reaches this tab. */}
      <ApprovalPinSection />

      {!canConfigureWorkflows ? null : (
      <>
      {/* Summary Stats */}
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div className="flex items-center gap-3 p-4 bg-white border border-gray-200 rounded-lg shadow-sm">
          <div className="p-2.5 bg-indigo-50 rounded-lg">
            <ShieldCheck className="w-5 h-5 text-indigo-600" />
          </div>
          <div>
            <p className="text-2xl font-bold text-gray-900">{activeCount}</p>
            <p className="text-xs text-gray-500">
              Active Workflow{activeCount !== 1 ? 's' : ''}
            </p>
          </div>
        </div>
        {/* F-1411-D: this tab never read the pending requests, so it states no
            count of its own (a "0" here was a false zero); they live in the inbox. */}
        <Link
          to="/approvals"
          className="flex items-center gap-3 p-4 bg-white border border-gray-200 rounded-lg shadow-sm hover:bg-gray-50"
        >
          <div className="p-2.5 bg-orange-50 rounded-lg">
            <Clock className="w-5 h-5 text-orange-600" />
          </div>
          <div>
            <p className="text-sm font-semibold text-gray-900">Open the approvals inbox</p>
            <p className="text-xs text-gray-500">Requests waiting for approval are listed there</p>
          </div>
        </Link>
      </div>

      {/* Workflow Rules Section */}
      <div>
        <div className="flex items-center gap-2 mb-3">
          <Shield className="w-4 h-4 text-indigo-600" />
          <h2 className="text-sm font-semibold text-gray-900">
            Workflow Rules ({workflows.length})
          </h2>
        </div>
        {loadingWorkflows ? (
          <div className="flex items-center justify-center py-10 text-gray-500">
            <Loader2 className="w-5 h-5 animate-spin mr-2" />
            <span className="text-sm">Loading workflow rules...</span>
          </div>
        ) : (
          <div className="space-y-3">
            {workflows.map((workflow) => (
              <WorkflowCard
                key={workflow.id}
                workflow={workflow}
                onToggle={handleToggle}
                onSave={handleSave}
              />
            ))}
          </div>
        )}
      </div>
      </>
      )}
    </div>
  );
}

export default ApprovalWorkflows;
