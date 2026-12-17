export type TaskStatus =
  | "idle"
  | "pending"
  | "running"
  | "settling"
  | "waiting_approval"
  | "paused"
  | "completed"
  | "blocked"
  | "failed"
  | "stopped";

export interface HealthResponse {
  ok: boolean;
  service: string;
  version: string;
  auth_required: boolean;
  static_ui_ready: boolean;
}

export interface TaskTransition {
  ts: number;
  from: string;
  to: string;
  reason: string;
}

export interface GoalCriterionRecord {
  id: string;
  description: string;
  kind: string;
  path?: string | null;
  status: string;
  required_keys?: string[];
  nonempty_list_keys?: string[];
  min_items?: number;
  min_bytes?: number;
  verified_by_runtime?: boolean;
  proof_reason?: string;
}

export interface GoalProposedRevision {
  proposal_id: string;
  proposed_by: string;
  base_version: number;
  ts: number;
  rationale: string;
  proposed_objective?: string | null;
  proposed_scope?: string[] | null;
  status: string;
  user_note?: string;
}

export interface GoalDocument {
  goal_id: string;
  version: number;
  status: string;
  status_reason: string;
  objective: string;
  scope: string[];
  criteria: GoalCriterionRecord[];
  proposed_revision?: GoalProposedRevision | null;
  clarification_questions?: string[];
  updated_at?: number;
}

export interface GoalSummary {
  goal_id?: string;
  version?: number;
  status?: string;
  status_reason?: string;
  criteria_total?: number;
  criteria_proved?: number;
  has_pending_proposal?: boolean;
  drift_events_count?: number;
}

export interface TaskSummary {
  automation_limits?: {
    max_wall_s: number | null;
    max_waves: number | null;
    wave_max_turns: number | null;
  };
  outcome?: { acceptance?: {
    status: string;
    summary?: string;
    checks?: { check_id: string; status: string; detail?: string; path?: string }[];
  } };
  accepted_by_user?: boolean;
  raw_status?: string;
  stop_reason?: string;
  cost_usd?: number | null;
  cost_known?: boolean;
  elapsed_s?: number | null;
  turns?: number | null;
  goal_summary?: GoalSummary | null;
  team_summary?: Record<string, unknown> | null;
  cancel_requested?: boolean;
  cancel_acknowledged?: boolean;
  cancel_reason?: string;
}

export interface TaskListItem {
  interaction_mode?: "chat" | "autonomous" | null;
  source_chat_id?: string | null;
  task_id: string;
  kind: "run" | "campaign";
  title: string;
  objective?: string;
  status: TaskStatus;
  status_reason?: string;
  profile: string;
  provider_alias: string;
  model_id?: string;
  workdir: string;
  session_dir: string;
  created_at: number;
  updated_at: number;
  summary?: TaskSummary;
}

export interface TaskRecord extends TaskListItem {
  objective: string;
  mode: string;
  sandbox: string;
  airgap: boolean;
  max_cost_usd?: number | null;
  started_at?: number | null;
  ended_at?: number | null;
  transitions: TaskTransition[];
  summary: TaskSummary;
}

export interface TaskSnapshot {
  task: TaskRecord;
  goal_summary: GoalSummary | null;
  events_count: number;
  last_seq: number;
  dual_graph_summary: DualGraphSummary;
}

export interface RillEvent {
  seq: number;
  ts: number;
  task_id: string;
  type: string;
  actor: string;
  payload: Record<string, unknown>;
  schema_version: number;
}

export interface ExplorationNode {
  id: string;
  kind: string;
  label: string;
  summary: string;
  state: string;
  path?: string | null;
  scope?: string;
  stale?: boolean;
  turns?: number | null;
  cost_usd?: number | null;
}

export interface AssetNode {
  id: string;
  kind: string;
  label: string;
  path: string;
}

export interface GraphEdge {
  from: string;
  rel: string;
  to: string;
}

export interface GraphAnchor {
  exploration_id: string;
  asset_id: string;
  rel: string;
}

export interface DualGraphSummary {
  exploration_nodes: number;
  exploration_edges: number;
  asset_nodes: number;
  asset_edges: number;
  anchors: number;
}

export interface DualGraphDTO {
  task_id: string;
  exploration: {
    nodes: ExplorationNode[];
    edges: GraphEdge[];
  };
  assets: {
    nodes: AssetNode[];
    edges: GraphEdge[];
  };
  anchors: GraphAnchor[];
  freshness: {
    total?: number;
    fresh?: number;
    stale?: number;
    missing?: number;
  } | null;
  summary: DualGraphSummary;
}

export interface TeamMember {
  name: string;
  role?: string;
  status?: string;
  turns?: number;
  cost_usd?: number | null;
  model?: string;
  summary?: string;
}

export interface TaskArtifact {
  path: string;
  root: "session" | "workdir";
  size_bytes: number;
  mtime: number;
}

export interface FilePreviewResponse {
  task_id: string;
  root: "workdir" | "session";
  path: string;
  size_bytes: number;
  truncated: boolean;
  content: string;
}

export interface ProviderCheck {
  api_base: string;
  protocol: string;
  saved_alias?: string;
  api_key?: string;
}

export interface ModelProfilePublic {
  has_saved_key?: boolean;
  builtin_alias?: boolean;
  alias: string;
  model: string;
  api_base: string;
  protocol: string;
  api_key_env: string;
  source: string;
  pricing_status: string;
  pricing_per_1m?: Record<string, number> | null;
  max_concurrency: number;
  default_effort: "low" | "medium" | "high";
  description: string;
  key_configured: boolean;
  default?: boolean;
}

export interface ModelsListResponse {
  default: string;
  models: ModelProfilePublic[];
}

export interface ResolvedConfigResponse {
  values: Record<string, unknown>;
  sources: Record<string, string>;
  workspace_trusted: boolean;
  workspace_trust_scopes?: string[];
  blocked_workspace_keys: string[];
}

export interface SkillInfoPublic {
  name: string;
  description: string;
  source: string;
  skill_dir: string;
  skill_file: string;
  plugin?: string | null;
  enabled: boolean;
  trusted: boolean;
  active: boolean;
  blocked_reason: string;
  source_priority?: number;
  effective?: boolean;
  shadowed_by?: string;
  conflicts?: {
    name: string;
    description: string;
    source: string;
    source_priority?: number;
    plugin?: string | null;
    skill_dir: string;
    skill_file: string;
    trusted: boolean;
    enabled: boolean;
    active: boolean;
    effective: boolean;
    blocked_reason: string;
  }[];
  content?: string;
}

export type ExtensionTrustScope = "skills" | "plugins";

export interface PluginInfoPublic {
  name: string;
  version: string;
  description: string;
  source: string;
  root_dir: string;
  manifest_path: string;
  author: string;
  skills_dirs: string[];
  rule_files: string[];
  mcp_server_names: string[];
  enabled: boolean;
  trusted: boolean;
  active: boolean;
  blocked_reason: string;
  errors: string[];
  source_priority?: number;
  effective?: boolean;
  shadowed_by?: string;
  conflicts?: {
    name: string;
    version: string;
    source: string;
    source_priority?: number;
    root_dir: string;
    trusted: boolean;
    enabled: boolean;
    active: boolean;
    effective: boolean;
    blocked_reason: string;
    errors: string[];
  }[];
  mcp_server_states?: Record<string, { declared: boolean; enabled: boolean; callable: boolean }>;
}

export interface ExtensionsListResponse {
  workspace: string;
  trusted_scopes?: string[];
  trusted_skills: boolean;
  trusted_plugins: boolean;
  trusted_mcp: boolean;
  mcp?: {
    declared_count: number;
    enabled_count: number;
    callable_count: number;
    runtime_available: boolean;
  };
  skills: SkillInfoPublic[];
  skill_entries?: SkillInfoPublic[];
  plugins: PluginInfoPublic[];
  plugin_entries?: PluginInfoPublic[];
  rule_report?: {
    budget_chars: number;
    per_file_budget_chars: number;
    total_injected_chars: number;
    included_count: number;
    truncated_count: number;
    guidance_skipped_count: number;
    rules: unknown[];
  };
}

export interface DoctorCheck {
  name: string;
  ok: boolean;
  detail: string;
  severity?: string;
}

export interface DoctorResponse {
  extras?: { mcp_sdk?: boolean };
  extensions?: {
    skills_total: number;
    skills_active: number;
    skills_untrusted: string[];
    plugins_total: number;
    plugins_active: number;
    plugins_untrusted: string[];
  };
  ok: boolean;
  version: string;
  workspace: string;
  checks: DoctorCheck[];
  models?: ModelProfilePublic[];
}

export interface DeliveryCheck {
  kind: "file_nonempty" | "json_valid" | "json_schema" | "junit_passed" | "human_review";
  path?: string;
  required_keys?: string[];
  nonempty_list_keys?: string[];
  min_items?: number;
  min_bytes?: number;
}

export interface CreateTaskInput {
  delivery_checks?: DeliveryCheck[];
  interaction_mode?: "chat" | "autonomous";
  source_chat_id?: string;
  deliverable?: string;
  acceptance?: "file_nonempty" | "json_valid" | "human_review";
  max_waves?: number | "unlimited";
  wave_max_turns?: number | null;
  max_wall_s?: number | "unlimited";
  task: string;
  workdir: string;
  kind: "run" | "campaign";
  title?: string;
  profile?: "neutral" | "objective" | "security";
  mode?: "audit" | "ctf";
  provider?: string;
  effort?: "low" | "medium" | "high";
  sandbox?: "local" | "docker";
  airgap?: boolean;
  max_turns?: number | null;
  max_total_cost?: number | "unlimited" | null;
  enable_goal_tool?: boolean;
  enable_team_tool?: boolean;
  settlement_enabled?: boolean;
}

export interface AddModelInput {
  clear_key?: boolean;
  alias: string;
  model: string;
  api_base: string;
  protocol: string;
  api_key_env?: string;
  api_key?: string;
  input_price_per_1m?: number | null;
  output_price_per_1m?: number | null;
  cached_price_per_1m?: number | null;
  free?: boolean;
  max_concurrency?: number;
  default_effort?: "low" | "medium" | "high";
  description?: string;
  set_as_default?: boolean;
}

export type PageId = "automation" | "new" | "tasks" | "usage" | "schedules";
export type TaskTabId = "chat" | "activity" | "graph" | "team" | "files" | "raw";

export interface UiPrefs {
  colors?: import("./colors").ColorSettings;
  theme: "dark" | "light" | "system";
  fontSize: number;
  compact: boolean;
  motion: boolean;
}

// ---------------------------------------------------------------------------
// Phase 3: resident worker, global budget, schedules, autostart
// ---------------------------------------------------------------------------

export interface TaskCheckpointInfo {
  path: string;
  exists: boolean;
  valid: boolean;
  error: string | null;
  last_completed_wave: number | null;
  waves: number;
  updated_at: number | null;
}

export interface RecoveryHistoryEntry {
  ts?: number;
  at?: number;
  kind?: string;
  message?: string;
  exit_code?: number | null;
  [key: string]: unknown;
}

export interface TaskRecoveryView {
  category: string;
  label: string;
  retryable: boolean;
  auto_retry: boolean;
  attempts: number;
  next_retry_at: number | null;
  last_failure: { kind?: string; message?: string; ts?: number; exit_code?: number | null } | null;
  history_count: number;
  history: RecoveryHistoryEntry[];
  checkpoint?: TaskCheckpointInfo;
}

export interface TaskSnapshot {
  task: TaskRecord;
  goal_summary: GoalSummary | null;
  events_count: number;
  last_seq: number;
  dual_graph_summary: DualGraphSummary;
  recovery?: TaskRecoveryView;
  checkpoint?: TaskCheckpointInfo | null;
  stage?: string;
  elapsed_s?: number | null;
  used_budget_usd?: number | null;
  cost_known?: boolean;
  max_cost_usd?: number | null;
  attempts?: number;
  next_retry_at?: number | null;
}

export interface TaskListQuery {
  status?: string;
  group?: "all" | "automation" | "history";
  kind?: "run" | "campaign";
  interaction_mode?: "chat" | "autonomous";
  q?: string;
  limit?: number;
  offset?: number;
}

export interface TaskListResponse {
  count: number;
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
  tasks: TaskListItem[];
}

export interface BudgetPeriodSummary {
  key: string;
  limit_usd: number | null;
  settled_usd: number;
  reserved_usd: number;
  committed_usd: number;
  remaining_usd: number | null;
  exhausted: boolean;
  cost_known: boolean;
  unknown_pricing_calls: number;
  entries_count: number;
}

export interface GlobalBudgetSummary {
  timezone: string;
  now: number;
  day_key: string;
  month_key: string;
  day_resets_at: number;
  month_resets_at: number;
  daily_limit_usd: number | null;
  monthly_limit_usd: number | null;
  unknown_pricing_policy: string;
  day: BudgetPeriodSummary;
  month: BudgetPeriodSummary;
  today_spent_usd: number;
  month_spent_usd: number;
  today_remaining_usd: number | null;
  month_remaining_usd: number | null;
  unknown_pricing_calls_today: number;
  reservations_count: number;
  entries_count: number;
  exhausted: boolean;
  exhausted_reason: string | null;
}

export interface BudgetSettings {
  daily_limit_usd: number | null;
  monthly_limit_usd: number | null;
  timezone: string;
  unknown_pricing_policy: "block" | "allow";
}

export interface BudgetEntry {
  ts?: number;
  task_id?: string;
  kind?: string;
  amount_usd?: number;
  day?: string;
  month?: string;
  [key: string]: unknown;
}

export interface BudgetResponse {
  summary: GlobalBudgetSummary;
  settings: BudgetSettings;
}

export interface WorkerConfig {
  worker: Record<string, number | boolean>;
  recovery: Record<string, boolean>;
  budget: BudgetSettings;
}

export interface AutostartStatus {
  platform: string;
  supported: boolean;
  installed: boolean;
  enabled: boolean;
  method?: string | null;
  target?: string | null;
  detail?: string;
  admin_required?: boolean;
}

export interface WorkerStatus {
  online: boolean;
  accepting: boolean;
  state: string;
  worker_id: string | null;
  pid: number | null;
  started_at: number | null;
  heartbeat_at: number | null;
  heartbeat_age_s: number | null;
  stale_after_s: number;
  active_tasks: string[];
  active_count: number;
  queue_length: number;
  pending_tasks: string[];
  max_concurrent_tasks: number;
  max_concurrent_tasks_per_workspace: number;
  auto_recover: boolean;
  max_retries: number;
  home: string;
  log_path: string;
  config_path: string;
  config?: WorkerConfig;
  budget?: GlobalBudgetSummary | null;
  autostart?: AutostartStatus | null;
}

export interface WorkerAutostartResponse {
  status: AutostartStatus;
  plan: {
    platform: string;
    supported: boolean;
    method: string | null;
    target: string | null;
    admin_required: boolean | null;
    files: string[];
  };
}

export interface ScheduleRun {
  run_id: string;
  scheduled_for: number;
  trigger: "scheduled" | "manual" | string;
  status: string;
  task_id?: string | null;
  error?: string | null;
  cost_usd?: number | null;
  started_at?: number;
  finished_at?: number | null;
  [key: string]: unknown;
}

export interface ScheduleDetail {
  schedule_id: string;
  title: string;
  task: string;
  workdir: string;
  kind: "once" | "interval" | "daily" | "weekly" | "cron";
  timezone: string;
  enabled: boolean;
  misfire_policy: string;
  overlap_policy: string;
  per_run_cost_usd: number;
  total_budget_usd: number | null;
  at?: number;
  every_s?: number;
  time?: string;
  weekdays?: number[];
  cron?: string;
  enabled_field?: boolean;
  created_at: number;
  updated_at: number;
  last_run_at?: number | null;
  last_task_id?: string | null;
  spent_usd: number;
  remaining_budget_usd: number | null;
  unfinished_runs: number;
  next_run_at: number | null;
  runs: ScheduleRun[];
  runs_count: number;
  [key: string]: unknown;
}

export interface ScheduleInput {
  title?: string;
  task: string;
  workdir: string;
  kind?: ScheduleDetail["kind"];
  at?: string | number;
  every_s?: number | string;
  time?: string;
  weekdays?: string[] | number[];
  cron?: string;
  timezone?: string;
  enabled?: boolean;
  misfire_policy?: "skip" | "run_once";
  per_run_cost_usd: number;
  total_budget_usd?: number | null;
  provider?: string;
  profile?: string;
  sandbox?: string;
  airgap?: boolean;
  acceptance?: "file_nonempty" | "json_valid" | "human_review";
  deliverable?: string | null;
  max_waves?: number;
  wave_max_wall_s?: number;
  stall_timeout_s?: number;
  stuck_hard_stop?: number;
}
